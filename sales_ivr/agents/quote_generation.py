"""Quote generation: price the selected product with the rating engine. No model involved."""

from __future__ import annotations

from sales_ivr.catalog.loader import get_product
from sales_ivr.config import InsuranceProduct
from sales_ivr.errors import RatingError
from sales_ivr.models import AgentHandoff, IVRResponse, IVRState, QuoteResult
from sales_ivr.models.enums import OrchestratorNode
from sales_ivr.pricing.engine import PremiumBreakdown, PricingEngine
from sales_ivr.runtime import get_catalog

ENGINE = PricingEngine()


def _cheaper_tier(product: InsuranceProduct, tier_id: str) -> str:
    """The next tier down in price, for a caller who said the quote was too high."""

    current = next(t.base_premium_monthly for t in product.tiers if t.tier_id == tier_id)
    lower = [t for t in product.tiers if t.base_premium_monthly < current]
    if not lower:
        raise RatingError("There is no cheaper tier to offer")
    return max(lower, key=lambda t: t.base_premium_monthly).tier_id


def _script(product: InsuranceProduct, breakdown: PremiumBreakdown) -> str:
    if breakdown.premium_basis == "term":
        price = f"a one-time premium of ${breakdown.monthly:.2f} for the policy term"
    else:
        price = f"${breakdown.monthly:.2f} a month, or ${breakdown.annual:.2f} if you pay yearly"
    return (
        f"For {product.name}, {breakdown.tier_name} tier, the estimate is {price}. "
        f"The coverage limit is {breakdown.coverage_limit}. "
        "This is a preliminary estimate, not a final offer."
    )


def quote_generation(state: IVRState) -> IVRState:
    session = state.session
    revising = state.recalculate_quote
    state.recalculate_quote = False
    try:
        if session.caller_profile.state is None:
            raise RatingError("The caller's state is unknown")
        product = get_product(list(get_catalog()), session.selected_product_id or "")
        if product is None or session.selected_tier_id is None:
            raise RatingError("No product and tier were selected")
        tier_id = session.selected_tier_id
        if revising:
            tier_id = _cheaper_tier(product, tier_id)
        breakdown = ENGINE.calculate(
            product, tier_id, session.rating_attributes, state=session.caller_profile.state
        )
    except RatingError as exc:
        # On a failed revision the earlier quote still stands for the human agent.
        state.route_to_handoff = True
        state.append_audit(OrchestratorNode.QUOTE_GENERATION, "failed", str(exc))
        state.handoffs.append(
            AgentHandoff(
                from_node=OrchestratorNode.QUOTE_GENERATION,
                to_node=OrchestratorNode.HANDOFF,
                reason="quote_failed",
            )
        )
        return state

    session.selected_tier_id = tier_id
    session.quote = QuoteResult(
        product_id=product.product_id,
        product_line=product.product_line,
        tier_id=tier_id,
        premium_basis=breakdown.premium_basis,
        quote_amount_monthly=breakdown.monthly,
        quote_amount_annual=breakdown.annual,
        coverage_summary=breakdown.summary,
        ivr_script=_script(product, breakdown),
        collected_factors={r.attribute: r.value for r in breakdown.rated},
    )
    session.ivr_responses.append(
        IVRResponse(
            text=session.quote.ivr_script,
            node=OrchestratorNode.QUOTE_GENERATION,
            prompt_type="quote",
        )
    )
    state.append_audit(
        OrchestratorNode.QUOTE_GENERATION,
        "success",
        f"Quote ${breakdown.monthly:.2f} for {product.product_id}/{tier_id}",
        rating=breakdown.as_tool_payload()["rating_breakdown"],
    )
    state.handoffs.append(
        AgentHandoff(
            from_node=OrchestratorNode.QUOTE_GENERATION,
            to_node=OrchestratorNode.COMPLIANCE,
            reason="quote_ready",
        )
    )
    return state
