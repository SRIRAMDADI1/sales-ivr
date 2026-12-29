"""Call intake: clean the transcript and work out whether the desk is open."""

from __future__ import annotations

from datetime import datetime, time
from zoneinfo import ZoneInfo

from sales_ivr.config import RuntimeConfig
from sales_ivr.models import AgentHandoff, IVRResponse, IVRState
from sales_ivr.models.enums import OrchestratorNode
from sales_ivr.runtime import get_config


def is_after_hours(runtime: RuntimeConfig, now: datetime | None = None) -> bool:
    """True when the agent desk is closed. Handles a closed period that spans midnight."""

    zone = ZoneInfo(runtime.timezone)
    local = (now.astimezone(zone) if now else datetime.now(zone)).time()
    start = time.fromisoformat(runtime.after_hours_start)
    end = time.fromisoformat(runtime.after_hours_end)
    if start <= end:
        return start <= local < end
    return local >= start or local < end


def call_intake(state: IVRState) -> IVRState:
    session = state.session
    session.after_hours = session.after_hours or is_after_hours(get_config().runtime)
    session.utterances = [u for u in session.utterances if u.text.strip()]
    session.ivr_responses.append(
        IVRResponse(
            text="Thanks for calling. Let me pull up your information.",
            node=OrchestratorNode.CALL_INTAKE,
        )
    )
    state.append_audit(
        OrchestratorNode.CALL_INTAKE,
        "success",
        f"utterances={len(session.utterances)}",
        after_hours=session.after_hours,
    )
    state.handoffs.append(
        AgentHandoff(
            from_node=OrchestratorNode.CALL_INTAKE,
            to_node=OrchestratorNode.CALLER_ID,
            reason="session_parsed",
        )
    )
    return state
