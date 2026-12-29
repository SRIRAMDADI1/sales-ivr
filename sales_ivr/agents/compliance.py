"""Compliance: apply the state pack in code and withhold the quote when it fails."""

from __future__ import annotations

from sales_ivr.compliance.gate import evaluate
from sales_ivr.models import AgentHandoff, IVRResponse, IVRState
from sales_ivr.models.enums import OrchestratorNode, SessionStatus
from sales_ivr.runtime import get_compliance_dir


def compliance(state: IVRState) -> IVRState:
    session = state.session
    quote = session.quote
    texts = [quote.ivr_script, quote.coverage_summary] if quote else []
    result = evaluate(get_compliance_dir(), session.caller_profile.state, texts)
    if quote is None:
        result.compliance_passed = False
        result.violations.append("There is no quote to approve.")
    session.compliance = result

    if result.compliance_passed:
        session.ivr_responses.append(
            IVRResponse(
                text=" ".join(d.text for d in result.disclosures),
                node=OrchestratorNode.COMPLIANCE,
                prompt_type="disclosure",
            )
        )
        if session.quote_only:
            session.status = SessionStatus.QUOTED
        to_node = OrchestratorNode.OBJECTION_HANDLING
    else:
        state.route_to_handoff = True
        session.ivr_responses.append(
            IVRResponse(
                text="I need to transfer you to a licensed agent to complete this quote.",
                node=OrchestratorNode.COMPLIANCE,
                prompt_type="handoff",
            )
        )
        to_node = OrchestratorNode.HANDOFF

    state.append_audit(
        OrchestratorNode.COMPLIANCE,
        "success" if result.compliance_passed else "failed",
        f"compliance_passed={result.compliance_passed}",
        violations=result.violations,
    )
    state.handoffs.append(
        AgentHandoff(
            from_node=OrchestratorNode.COMPLIANCE,
            to_node=to_node,
            reason="disclosures_complete" if result.compliance_passed else "compliance_failed",
        )
    )
    return state
