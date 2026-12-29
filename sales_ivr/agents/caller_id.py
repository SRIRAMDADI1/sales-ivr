"""Caller identification: match the session's own phone and ZIP against the CRM in code.

No model sees the CRM record or decides whether the caller is verified.
"""

from __future__ import annotations

from typing import Any

from sales_ivr.models import AgentHandoff, ExistingPolicy, IVRResponse, IVRState
from sales_ivr.models.enums import CallerType, OrchestratorNode
from sales_ivr.runtime import get_crm


def _find_customer(phone: str) -> dict[str, Any] | None:
    digits = phone.lstrip("+")[-10:]
    for customer in get_crm().get("customers", []):
        if str(customer.get("phone", ""))[-10:] == digits:
            return customer
    return None


def caller_id(state: IVRState) -> IVRState:
    session = state.session
    profile = session.caller_profile
    customer = _find_customer(session.caller_phone)
    given_zip = (profile.zip_code or "")[:5]

    verified = customer is not None and bool(given_zip) and customer["zip_code"] == given_zip
    failed = customer is not None and bool(given_zip) and not verified

    if customer is None:
        session.caller_type = CallerType.NEW_PROSPECT
        outcome = "not_in_crm"
    elif not verified:
        session.caller_type = CallerType.UNKNOWN
        outcome = "zip_mismatch" if failed else "zip_missing"
    else:
        session.existing_policies = [
            ExistingPolicy.model_validate(policy) for policy in customer.get("policies", [])
        ]
        session.caller_type = (
            CallerType.POLICYHOLDER if session.existing_policies else CallerType.RETURNING_CUSTOMER
        )
        profile.customer_id = customer["customer_id"]
        profile.state = profile.state or customer.get("state")
        profile.age_band = customer.get("age_band")
        profile.household_size = profile.household_size or customer.get("household_size")
        outcome = "verified"

    profile.verified = verified
    state.verification_attempts += 1
    state.verification_failed = failed
    if failed:
        state.route_to_handoff = True

    session.ivr_responses.append(
        IVRResponse(
            text="I couldn't verify your account." if failed else "Thanks, I have your information.",
            node=OrchestratorNode.CALLER_ID,
            prompt_type="handoff" if failed else "information",
        )
    )
    state.append_audit(OrchestratorNode.CALLER_ID, "failed" if failed else "success", outcome)
    state.handoffs.append(
        AgentHandoff(
            from_node=OrchestratorNode.CALLER_ID,
            to_node=OrchestratorNode.INTENT_ROUTER,
            reason="verification_failed" if failed else "caller_identified",
        )
    )
    return state
