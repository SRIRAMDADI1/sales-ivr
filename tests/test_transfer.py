import importlib

import pytest

from sales_ivr.agents.handoff import HandoffResult, handoff
from sales_ivr.agents.intent_router import IntentResult, intent_router
from sales_ivr.fixtures.loader import build_initial_state
from sales_ivr.models import CallerUtterance, CallSession
from sales_ivr.models.enums import HandoffQueue, Intent
from sales_ivr.transfer import HOLD_MESSAGE, human_transfer_payload, wants_human_agent


def _session(text: str, dtmf: str = "") -> CallSession:
    return CallSession(
        session_id="sess-transfer",
        caller_phone="15551234002",
        utterances=[CallerUtterance(turn=0, text=text)],
        dtmf_digits=dtmf,
    )


def test_transfer_payload_includes_links_the_website_can_open():
    payload = human_transfer_payload()
    assert payload["tel_url"] == "tel:+16108126519"
    assert payload["web_call_url"].startswith("https://teams.microsoft.com/l/call/0/0?users=4:")
    assert "16108126519" in payload["web_call_url"]


@pytest.mark.parametrize(
    "text",
    [
        "I want to speak to a representative",
        "Can you transfer me to a real person?",
        "Can I talk to someone?",
        "please connect me with a licensed agent",
        "talk to customer service",
        "get me a human",
        "I need an agent",
        "representative please",
        "operator",
        "0",
    ],
)
def test_requests_for_a_person_are_recognized(text):
    assert wants_human_agent(text)


@pytest.mark.parametrize(
    "text",
    [
        "I need a quote for auto insurance",
        "My phone is 555-123-4001",
        "I need life insurance for one person",
        "I want renters insurance for a single person",
        "I want a policy for someone who drives for Uber",
        "I'm a real estate agent and need E&O cover",
        "I need an agent E&O policy",
        "I'm an owner operator with one truck",
        "I run a customer service company",
        "I want to talk to you about life insurance for one person",
    ],
)
def test_describing_coverage_is_not_a_request_for_a_person(text):
    assert not wants_human_agent(text)


def test_intent_router_holds_a_human_request_even_if_the_model_disagrees(monkeypatch):
    intent_mod = importlib.import_module("sales_ivr.agents.intent_router")
    monkeypatch.setattr(
        intent_mod,
        "run_structured_agent",
        lambda **_: IntentResult(
            intent=Intent.NEW_QUOTE,
            confidence=0.4,
            route_to_handoff=False,
            ivr_message="I can help you with a quote.",
        ),
    )

    state = intent_router(build_initial_state(_session("Please let me talk to a human.")))

    assert state.route_to_handoff is True
    assert state.session.intent == Intent.SPEAK_TO_AGENT
    assert state.next_node.value == "handoff"
    assert "hold" in state.session.ivr_responses[-1].text.lower()


def test_handoff_puts_the_caller_on_hold_and_records_the_agent_number(monkeypatch):
    handoff_mod = importlib.import_module("sales_ivr.agents.handoff")
    monkeypatch.setattr(
        handoff_mod,
        "run_structured_agent",
        lambda **_: HandoffResult(
            summary="Caller asked to speak with a person.",
            recommended_queue=HandoffQueue.SALES,
            priority=2,
            ivr_message="Please stay on the line.",
        ),
    )
    session = _session("I need to speak to a real person.", dtmf="0")
    session.intent = Intent.SPEAK_TO_AGENT

    state = handoff(build_initial_state(session))

    assert state.session.handoff is not None
    assert state.session.handoff.on_hold is True
    assert state.session.handoff.transfer_phone == "+16108126519"
    assert state.session.ivr_responses[-1].text == HOLD_MESSAGE
    assert state.session.ivr_responses[-1].prompt_type == "hold"
