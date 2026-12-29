from datetime import UTC, datetime

import pytest

from sales_ivr.agents.call_intake import is_after_hours
from sales_ivr.agents.caller_id import caller_id
from sales_ivr.agents.context import carrier_note, session_snapshot
from sales_ivr.agents.intent_router import intent_router
from sales_ivr.errors import LLMOutputInvalid, LLMUnavailable, PipelineTimeout
from sales_ivr.fixtures.loader import build_initial_state
from sales_ivr.llm import azure_llm_enabled
from sales_ivr.llm.client import get_llm_unavailable_reason
from sales_ivr.llm.tools import run_tool
from sales_ivr.models import CallerProfile, CallerUtterance, CallSession
from sales_ivr.runtime import get_config


def _state(text="I need an auto quote", phone="15551234001", zip_code="90210", state="CA"):
    return build_initial_state(
        CallSession(
            session_id="t",
            caller_phone=phone,
            utterances=[CallerUtterance(turn=0, text=text)],
            caller_profile=CallerProfile(zip_code=zip_code, state=state),
        )
    )


def test_llm_availability_matches_reported_reason():
    assert azure_llm_enabled() is False
    assert get_llm_unavailable_reason()


def test_model_agents_raise_a_typed_error_without_azure():
    with pytest.raises(LLMUnavailable, match="Azure"):
        intent_router(_state())


def test_identity_is_decided_by_code_from_phone_and_zip():
    match = caller_id(_state())
    assert match.session.caller_profile.verified is True
    assert match.session.caller_profile.customer_id == "CUST-10001"

    mismatch = caller_id(_state(zip_code="00000"))
    assert mismatch.verification_failed is True
    assert mismatch.route_to_handoff is True
    assert mismatch.session.caller_profile.customer_id is None
    assert mismatch.session.existing_policies == []

    missing = caller_id(_state(zip_code=None))
    assert missing.session.caller_profile.verified is False
    assert missing.verification_failed is False

    stranger = caller_id(_state(phone="15559990000"))
    assert stranger.session.caller_type.value == "new_prospect"


def test_prompts_do_not_carry_contact_or_account_identifiers():
    text = str(session_snapshot(caller_id(_state())))
    for private in ("15551234001", "90210", "CUST-10001", "POL-AUTO001", "35-44"):
        assert private not in text


def test_tools_are_limited_to_the_agents_list_and_the_callers_state():
    assert "not available" in run_tool("lookup_crm", "{}", allowed=("lookup_crm",))
    assert "not available" in run_tool("list_products", "{}", allowed=(), state="CA")
    ohio = run_tool("list_products", '{"state": "CA"}', allowed=("list_products",), state="OH")
    assert "auto-personal" in ohio
    assert "workers-comp" not in ohio


def test_agent_repairs_once_then_reports_invalid_output(script):
    fake = script(IntentRouterAgent=[{"intent": "nonsense"}, {"intent": "new_quote"}])
    assert intent_router(_state()).session.intent.value == "new_quote"
    assert len(fake.calls) == 2

    script(IntentRouterAgent={"intent": "nonsense"})
    with pytest.raises(LLMOutputInvalid):
        intent_router(_state())


def test_agent_stops_at_the_tool_round_limit_and_at_the_deadline(script):
    from sales_ivr.agents.product_recommendation import product_recommendation

    script(ProductRecommendationAgent={"tool": "list_products"})
    with pytest.raises(LLMOutputInvalid, match="tool rounds"):
        product_recommendation(_state())

    late = _state()
    late.deadline = 0.0
    with pytest.raises(PipelineTimeout):
        product_recommendation(late)


def test_after_hours_uses_the_desk_time_zone():
    runtime = get_config().runtime
    assert is_after_hours(runtime, datetime(2026, 1, 15, 4, 0, tzinfo=UTC))  # 11 PM ET
    assert not is_after_hours(runtime, datetime(2026, 1, 15, 17, 0, tzinfo=UTC))  # noon ET


def test_carrier_note_comes_from_the_catalog():
    assert "ND, OH, WA, WY" in carrier_note()
