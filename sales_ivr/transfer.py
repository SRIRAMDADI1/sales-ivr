"""Recognize a request for a person and describe the call the visitor can start."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

# Live agent line. National form is what we say and show; E.164 is what we dial.
DEFAULT_HUMAN_AGENT_PHONE = "610-812-6519"

HOLD_MESSAGE = "Please hold for an agent. Tap the call button to start the call."

# Only phrases about contacting somebody. Words such as "person" or "agent" also describe
# who a policy is for ("life insurance for one person"), so they never count on their own.
# Anything less direct is left to the conversation agent's request_human field.
_ADJ = r"(?:(?:real|live|human|actual|licensed|insurance|sales|service|different)\s+)"
_ARTICLE = r"(?:(?:a|an|the|your|some|any|another)\s+)"
_PERSON = r"(?:human(?:\s+being)?|person|someone|somebody|agent|representative|rep|operator|customer service)"
_WHO = rf"{_ARTICLE}?{_ADJ}{{0,2}}{_PERSON}\b"
_HUMAN_REQUEST = re.compile(
    rf"\b(?:talk|speak|speaking|chat)\s+(?:to|with)\s+{_WHO}"
    rf"|\b(?:connect|transfer|route|put)\s+(?:me\s+)?(?:through\s+)?(?:to|with)\s+{_WHO}"
    rf"|\b(?:get|give)\s+me\s+{_WHO}(?=\s*(?:please|now|$|[.!?,]))"
    rf"|\b(?:need|want|reach)\s+{_ARTICLE}?{_ADJ}{{0,2}}(?:human|agent|representative|operator)"
    r"(?=\s*(?:please|now|$|[.!?,]))"
    r"|^\s*(?:(?:live|human|real)\s+)?(?:operator|agent|representative|human|person)(?:\s+please)?\W*$"
    r"|^\s*0\s*$",
    re.IGNORECASE,
)


def human_agent_phone() -> str:
    """Configured agent number, falling back to the live line."""

    try:
        from sales_ivr.runtime import get_config

        configured = (get_config().runtime.human_agent_phone or "").strip()
    except Exception:
        configured = ""
    return configured or DEFAULT_HUMAN_AGENT_PHONE


def to_e164(phone: str) -> str:
    digits = re.sub(r"\D", "", phone)
    if len(digits) == 10:
        digits = "1" + digits
    return f"+{digits}" if digits else ""


def display_phone(phone: str) -> str:
    digits = re.sub(r"\D", "", phone)
    national = digits[-10:] if len(digits) >= 10 else digits
    if len(national) == 10:
        return f"{national[:3]}-{national[3:6]}-{national[6:]}"
    return phone.strip()


_HANDOFF_PROMISE = re.compile(
    r"("
    r"human follow-?up"
    r"|ready for a human"
    r"|connect you"
    r"|transfer you"
    r"|stay on the line"
    r"|hold while"
    r"|call (an |a )?(agent|person|human|representative)"
    r")",
    re.IGNORECASE,
)
_AGREES = re.compile(
    r"^\s*(yes|yeah|yep|yup|ok|okay|sure|please|do it|go ahead|connect|call|sounds good|that works)\b",
    re.IGNORECASE,
)


def wants_human_agent(text: str) -> bool:
    """True when the caller is asking to leave the automated IVR for a person."""

    return bool(_HUMAN_REQUEST.search(text or ""))


def agrees_to_human_offer(user_text: str, previous_assistant: str) -> bool:
    """Yes / do it, after the assistant offered to bring in a person."""

    if not _AGREES.search(user_text or ""):
        return False
    return bool(_HANDOFF_PROMISE.search(previous_assistant or ""))


def promises_human_handoff(reply: str) -> bool:
    """The model described a handoff instead of starting the call."""

    return bool(_HANDOFF_PROMISE.search(reply or ""))


def human_transfer_payload() -> dict[str, Any]:
    """Dial instructions for the voice client and the handoff record."""

    phone = human_agent_phone()
    e164 = to_e164(phone)
    return {
        "action": "connect_human",
        "status": "on_hold",
        "destination_e164": e164,
        "destination_display": display_phone(phone),
        # The visitor's browser opens these. The website server cannot dial a phone.
        "tel_url": f"tel:{e164}",
        "web_call_url": f"https://teams.microsoft.com/l/call/0/0?users=4:{quote(e164)}",
    }
