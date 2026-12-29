"""ProductRecommendationAgent: choose product, tier and rating facts from the catalog.

The model chooses. Code checks the choice against the catalog and, later, prices it.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from sales_ivr.agents.context import carrier_note, session_snapshot
from sales_ivr.catalog.loader import filter_by_state, get_product
from sales_ivr.llm import run_structured_agent
from sales_ivr.models import AgentHandoff, IVRResponse, IVRState, RecommendedProduct
from sales_ivr.models.enums import OrchestratorNode
from sales_ivr.runtime import get_catalog, get_config


class ProductRecResult(BaseModel):
    recommended_products: list[RecommendedProduct] = Field(default_factory=list)
    selected_product_id: str | None = None
    selected_tier_id: str | None = None
    rating_attributes: dict[str, float] = Field(
        default_factory=dict,
        description="Real-world values the caller stated, keyed by required_factors names.",
    )
    route_to_handoff: bool = False
    ivr_message: str = ""
    notes: str = ""


SYSTEM = """You are ProductRecommendationAgent for an insurance sales IVR.
1) Call list_products, passing product_line when you can tell it from the conversation. It returns
   only products offered in the caller's state.
2) Read each name and description. Pick the product the caller actually asked for. Do not default
   to personal auto when they named another coverage. Respect min_age when the age is known.
3) Set selected_product_id, and selected_tier_id to the tier that fits what they asked for. With no
   preference stated, choose the middle tier.
4) Fill rating_attributes from the caller's own words, using the product's required_factors names
   plus any other rating fact they gave (deductible, claims_count, smoker as 0 or 1). Pass real
   measurements, never multipliers: driver_age 40, vehicle_year 2019, annual_mileage 9000.
   Omit anything the caller did not tell you. Never guess.
   A clean record, no accidents, or no claims always means claims_count 0. If the caller says nothing
   about their record or claims, omit claims_count.
5) List up to three recommended_products (id, line, name, score 0-1, rationale).
If nothing fits in that state, set route_to_handoff=true.
Do not state a price anywhere. Pricing happens after you finish.
Return JSON only.
"""


def product_recommendation(state: IVRState) -> IVRState:
    session = state.session
    result = run_structured_agent(
        agent_name="ProductRecommendationAgent",
        system_prompt=SYSTEM,
        user_payload={**session_snapshot(state), "carrier_note": carrier_note()},
        output_model=ProductRecResult,
        state=state,
        tools=("list_products",),
        use_capable_model=True,
    )

    home = session.caller_profile.state
    supported = home is not None and home in get_config().carrier.supported_states
    offered = filter_by_state(list(get_catalog()), home) if home and supported else []
    product = get_product(offered, result.selected_product_id or "")
    tier_ids = {t.tier_id for t in product.tiers} if product else set()

    session.recommended_products = [
        r for r in result.recommended_products if get_product(offered, r.product_id)
    ][:5]
    problem = None
    if result.route_to_handoff:
        problem = "agent found no suitable product"
    elif product is None:
        problem = f"product {result.selected_product_id} is not offered in {home}"
    elif result.selected_tier_id not in tier_ids:
        problem = f"tier {result.selected_tier_id} is not part of {product.product_id}"

    if problem:
        state.route_to_handoff = True
        session.selected_product_id = None
    else:
        session.selected_product_id = result.selected_product_id
        session.selected_tier_id = result.selected_tier_id
        session.rating_attributes = result.rating_attributes

    session.ivr_responses.append(
        IVRResponse(
            text=(
                "I couldn't find an eligible product."
                if problem or product is None
                else f"I recommend {product.name}."
            ),
            node=OrchestratorNode.PRODUCT_RECOMMENDATION,
            prompt_type="handoff" if problem else "recommendation",
        )
    )
    state.append_audit(
        OrchestratorNode.PRODUCT_RECOMMENDATION,
        "failed" if problem else "success",
        problem or f"selected={session.selected_product_id}/{session.selected_tier_id}",
        count=len(session.recommended_products),
    )
    state.handoffs.append(
        AgentHandoff(
            from_node=OrchestratorNode.PRODUCT_RECOMMENDATION,
            to_node=OrchestratorNode.HANDOFF if problem else OrchestratorNode.QUOTE_GENERATION,
            reason="no_eligible_products" if problem else "product_selected",
        )
    )
    return state
