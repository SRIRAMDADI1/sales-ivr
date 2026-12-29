"""Shared session snapshot helpers for LLM agent prompts."""

from __future__ import annotations

from typing import Any

from sales_ivr.catalog.jurisdictions import ALL_SET
from sales_ivr.models.session import IVRState
from sales_ivr.runtime import get_catalog, get_config


def carrier_note() -> str:
    """Eligibility summary built from the catalog, so prompts cannot drift from it."""

    config = get_config()
    limited = []
    for product in get_catalog():
        excluded = sorted(ALL_SET - set(product.eligible_states))
        if excluded and len(excluded) <= 10:
            limited.append(f"{product.name}: not offered in {', '.join(excluded)}")
        elif excluded:
            limited.append(f"{product.name}: offered in {len(product.eligible_states)} states only")
    return (
        f"{config.carrier.name} is appointed in {len(config.carrier.supported_states)} "
        f"jurisdictions. Limits: {'; '.join(limited)}."
    )


def session_snapshot(state: IVRState) -> dict[str, Any]:
    """What a model needs to help the caller. Phone, ZIP and customer ID stay out.

    So does the CRM age band: given "35-44", a model rates the caller as exactly 40.
    """

    s = state.session
    return {
        "channel": s.channel.value,
        "language": s.language,
        "caller_type": s.caller_type.value,
        "utterances": [
            {"turn": u.turn, "text": u.text, "confidence": u.confidence} for u in s.utterances
        ],
        "dtmf_digits": s.dtmf_digits,
        "after_hours": s.after_hours,
        "caller_profile": s.caller_profile.model_dump(exclude={"customer_id", "zip_code", "age_band"}),
        "existing_policies": [
            p.model_dump(mode="json", exclude={"policy_id"}) for p in s.existing_policies
        ],
        "intent": s.intent.value,
        "product_line_hint": s.product_line_hint.value if s.product_line_hint else None,
        "selected_product_id": s.selected_product_id,
        "quote": s.quote.model_dump(mode="json") if s.quote else None,
        "compliance": (
            s.compliance.model_dump(mode="json", include={"compliance_passed", "violations"})
            if s.compliance
            else None
        ),
        "objection_loop_count": state.objection_loop_count,
        "verification_failed": state.verification_failed,
    }
