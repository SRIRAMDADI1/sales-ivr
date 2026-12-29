from pathlib import Path

import pytest

from sales_ivr.fixtures.loader import build_initial_state, list_fixtures, load_session_fixture
from sales_ivr.models.enums import SessionStatus
from sales_ivr.orchestrator import compile_graph, run_session

FIXTURES = Path(__file__).resolve().parent.parent / "sales_ivr" / "fixtures" / "sessions"

AUTO = {
    "selected_product_id": "auto-personal",
    "selected_tier_id": "auto-standard",
    "rating_attributes": {"vehicle_year": 2020, "annual_mileage": 12000},
}
HANDOFF = {"summary": "s", "recommended_queue": "sales"}


def _run(name):
    return run_session(build_initial_state(load_session_fixture(FIXTURES / name)))


def test_graph_compiles():
    assert compile_graph() is not None


def test_list_fixtures():
    assert len(list_fixtures(FIXTURES)) >= 8


def test_passthrough_without_azure():
    """No Azure key → input session returned unchanged (zero mock processing)."""

    result = _run("auto_quote_ca.json")
    assert result.session.status == SessionStatus.IN_PROGRESS
    assert result.session.quote is None
    assert result.llm_usage == []
    assert result.audit_trail == []


def test_accepted_quote_is_priced_by_the_engine(script):
    fake = script(
        IntentRouterAgent={"intent": "new_quote", "confidence": 0.9},
        ProductRecommendationAgent=[
            {"tool": "list_products", "args": {"product_line": "auto"}},
            {**AUTO, "quote_amount_monthly": 1.23},
        ],
        ObjectionHandlingAgent={"quote_accepted": True},
    )
    session = _run("auto_quote_ca.json").session

    assert session.status == SessionStatus.QUOTE_ACCEPTED
    assert session.quote.quote_amount_monthly == pytest.approx(129.0 * 1.18, abs=0.01)
    assert session.compliance.compliance_passed is True
    assert any(d.disclosure_id == "ca-non-binding" for d in session.compliance.disclosures)
    assert len(fake.calls) == 4


def test_price_objection_steps_down_a_tier_then_hands_off(script):
    script(
        IntentRouterAgent={"intent": "new_quote"},
        ProductRecommendationAgent=AUTO,
        ObjectionHandlingAgent={"objection_type": "price", "recalculate_quote": True},
        HumanHandoffAgent=HANDOFF,
    )
    result = _run("auto_price_objection_ca.json")

    assert result.session.status == SessionStatus.HANDOFF
    assert result.session.quote.tier_id == "auto-basic"
    steps = [e.node.value for e in result.audit_trail]
    assert steps.count("quote_generation") == 3  # standard, basic, then nothing cheaper


@pytest.mark.parametrize(
    "choice",
    [
        {**AUTO, "selected_tier_id": "invented"},
        {**AUTO, "selected_product_id": "invented"},
        {**AUTO, "selected_product_id": "earthquake-residential"},
        {**AUTO, "rating_attributes": {"driver_age": 5}},
        {"route_to_handoff": True},
    ],
)
def test_ineligible_choices_go_to_a_person_without_a_price(script, choice):
    script(
        IntentRouterAgent={"intent": "new_quote"},
        ProductRecommendationAgent=choice,
        HumanHandoffAgent=HANDOFF,
    )
    session = _run("renters_quote_fl.json").session
    assert session.status == SessionStatus.HANDOFF
    assert session.quote is None


@pytest.mark.parametrize(
    ("fixture", "intent", "model_calls"),
    [
        ("verification_fail_ca.json", None, 1),
        ("speak_to_agent_tx.json", None, 1),
        ("billing_tx.json", "billing", 2),
        ("claims_tx.json", "claims_inquiry", 2),
        ("policy_change_ca.json", "policy_change", 2),
    ],
)
def test_service_calls_reach_a_person(script, fixture, intent, model_calls):
    # The router "forgets" to ask for a handoff. Code still sends these to a person.
    fake = script(IntentRouterAgent={"intent": intent}, HumanHandoffAgent=HANDOFF)
    result = _run(fixture)
    assert result.session.status == SessionStatus.HANDOFF
    assert result.session.quote is None
    assert len(fake.calls) == model_calls


@pytest.mark.live
def test_live_auto_quote():
    session = _run("auto_quote_ca.json").session
    assert session.status == SessionStatus.QUOTE_ACCEPTED
    assert session.quote.product_id == "auto-personal"
    assert session.quote.collected_factors["vehicle_year"] == 2020


@pytest.mark.live
def test_live_handoff():
    assert _run("speak_to_agent_tx.json").session.handoff is not None
