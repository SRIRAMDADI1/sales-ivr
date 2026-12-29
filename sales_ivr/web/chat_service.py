"""LLM conversation agent → CallSession JSON → Sales IVR pipeline → customer summary."""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from sales_ivr.agents.customer_presentation import format_customer_reply, present_pipeline_result
from sales_ivr.catalog.jurisdictions import ALL_CODES, normalize_state
from sales_ivr.errors import LLMError, LLMOutputInvalid, LLMUnavailable
from sales_ivr.fixtures.loader import build_initial_state
from sales_ivr.llm import ChatMessage, azure_llm_enabled, get_llm_client
from sales_ivr.llm.client import get_llm_unavailable_reason, parse_json_content
from sales_ivr.models import CallerProfile, CallerUtterance, CallSession, IVRState
from sales_ivr.models.enums import CallChannel, Intent
from sales_ivr.orchestrator import run_session
from sales_ivr.transfer import (
    HOLD_MESSAGE,
    agrees_to_human_offer,
    human_transfer_payload,
    promises_human_handoff,
    wants_human_agent,
)
from sales_ivr.web.sessions import ChatSession, get_store, new_session_id

logger = logging.getLogger(__name__)

SUPPORTED_STATES = frozenset(ALL_CODES)


PHONE_RE = re.compile(r"(\+?1?\s*[-.(]?\d{3}[-.)]?\s*\d{3}[-.]?\d{4})")
ZIP_RE = re.compile(r"\b(\d{5})(?:-\d{4})?\b")


class ConversationTurn(BaseModel):
    """Structured decision returned by the customer-facing conversation agent."""

    reply: str = Field(min_length=1)
    phone: str | None = None
    state: str | None = None
    zip_code: str | None = None
    insurance_need: str | None = None
    quote_details: str | None = None
    run_pipeline: bool = False
    request_human: bool = False
    change_summary: str | None = None


def _normalize_phone(raw: str) -> str | None:
    match = PHONE_RE.search(raw)
    if not match:
        return None
    digits = re.sub(r"\D", "", match.group(1))
    if len(digits) == 10:
        digits = "1" + digits
    if len(digits) == 11 and digits.startswith("1"):
        return digits
    return None


def _normalize_state(raw: str) -> str | None:
    """Resolve the agent's state field. A bare code is explicit here, even "OH" or "IN"."""

    code = raw.strip().upper()
    return code if code in SUPPORTED_STATES else normalize_state(raw)


def _extract_zip(raw: str) -> str | None:
    match = ZIP_RE.search(raw)
    return match.group(1) if match else None


CONVERSATION_SYSTEM = """You are FirstpassConversationAgent, the customer-facing insurance
assistant. You are a real conversational agent, not a form or scripted state machine.

Conversation rules:
- Respond naturally to whatever the customer says. You may answer harmless general questions,
  but stay honest about being an insurance quote assistant and gently return to their goal.
- Never force a fixed question order. Collect information in whatever order the customer offers.
- For a quote, you need a US phone number, a state (any of the 50 states or DC), ZIP code,
  and the kind of insurance/help requested. Rating details are optional: record what the customer
  gives, and never hold back a quote they asked for in order to collect more.
- Code checks the phone number, not you. Any 10 digits, or 11 starting with 1, are acceptable,
  including 555 numbers and the sample number from the welcome message. Copy the number into
  `phone` and never question whether it is real or whose it is. Ask again only if digits are missing.
- The state object below is authoritative. Return its complete current values, preserving prior
  facts unless the customer explicitly corrects or replaces them.
- `quote_details` is a concise consolidated description of current rating facts. When a customer
  changes a fact after a quote (for example, 2019 vehicle to 2022, or 9,000 miles to 15,000),
  rewrite quote_details so it contains the new value and not the obsolete one.
- Set run_pipeline=true only when the customer asks to create, show, update, revise, recalculate,
  or rerun a quote and all required contact/need fields are known. If something is missing, ask
  for it and leave run_pipeline=false.
- If the customer asks to talk to a human, a person, an agent, a representative, or an operator,
  or agrees to a handoff you already offered, set request_human=true and run_pipeline=false.
  Do not keep collecting insurance details. Do not describe a follow-up, a callback, or a later handoff.
  The reply must be exactly: "Please hold for an agent."
- After a quote, keep conversing. Answer questions, accept corrections, and rerun when asked.
- Do not claim a quote was calculated in `reply`; the pipeline result will be shown separately.
- Do not invent customer facts. Null means no new value was learned.
- Write reply the way a helpful person would talk. No em dashes, no en dashes, and no jargon such as pipeline, pass, or agent.
- Return ONLY one JSON object matching the supplied schema.

When the channel is voice, the customer is speaking and your reply is read aloud:
- Use one to three short spoken sentences. No markdown, bullets, asterisks, or URLs.
- Ask at most one question, and do not tell them to look at a screen or a side panel.
- Say money as words, like "about one hundred eighteen dollars a month".
- When you repeat a phone number, say the digits with pauses so they are easy to check.
"""


def _conversation_messages(chat: ChatSession) -> list[ChatMessage]:
    schema = ConversationTurn.model_json_schema()
    voice_note = ""
    if chat.channel == "voice":
        voice_note = (
            "\n\nThis turn is a live voice call. Follow the voice rules above. "
            "The reply field is spoken out loud, so write it for the ear."
        )
    system = (
        f"{CONVERSATION_SYSTEM}{voice_note}\n\n"
        f"Current normalized state:\n{json.dumps(chat.context(), default=str)}\n\n"
        f"Output schema:\n{json.dumps(schema)}"
    )
    messages = [ChatMessage(role="system", content=system)]
    # Bound context growth while retaining enough turns to resolve corrections and references.
    messages.extend(
        ChatMessage(role=item["role"], content=item["content"])
        for item in chat.messages[-20:]
    )
    return messages


def run_conversation_agent(chat: ChatSession) -> ConversationTurn:
    """Ask the web conversation agent to answer and update the normalized context."""

    client = get_llm_client()
    messages = _conversation_messages(chat)
    result = client.chat(
        agent_name="FirstpassConversationAgent",
        messages=messages,
        response_format={"type": "json_object"},
    )
    try:
        return ConversationTurn.model_validate(parse_json_content(result.content))
    except (LLMOutputInvalid, ValidationError):
        messages.extend(
            [
                ChatMessage(role="assistant", content=result.content or ""),
                ChatMessage(
                    role="user",
                    content="Return only valid JSON matching the schema. Preserve the known state.",
                ),
            ]
        )
        repair = client.chat(
            agent_name="FirstpassConversationAgent",
            messages=messages,
            response_format={"type": "json_object"},
        )
        try:
            return ConversationTurn.model_validate(parse_json_content(repair.content))
        except (LLMOutputInvalid, ValidationError) as exc:
            raise LLMOutputInvalid("The conversation agent returned invalid structured output.") from exc


def _apply_turn(chat: ChatSession, turn: ConversationTurn) -> None:
    """Apply validated values from the agent without letting malformed fields corrupt state."""

    if turn.phone:
        normalized_phone = _normalize_phone(turn.phone)
        if normalized_phone:
            chat.phone = normalized_phone
    if turn.state:
        normalized_state = _normalize_state(turn.state)
        if normalized_state in SUPPORTED_STATES:
            chat.state = normalized_state
    if turn.zip_code:
        normalized_zip = _extract_zip(turn.zip_code)
        if normalized_zip:
            chat.zip_code = normalized_zip
    if turn.insurance_need and turn.insurance_need.strip():
        chat.insurance_need = turn.insurance_need.strip()
    if turn.quote_details and turn.quote_details.strip():
        chat.quote_details = turn.quote_details.strip()


def _missing_quote_fields(chat: ChatSession) -> list[str]:
    required = {
        "phone number": chat.phone,
        "state": chat.state,
        "ZIP code": chat.zip_code,
        "insurance need": chat.insurance_need,
    }
    return [label for label, value in required.items() if not value]


def _next_quote_revision(chat: ChatSession) -> int:
    return len(chat.quote_history) + (2 if chat.pipeline_result is not None else 1)


TEXT_WELCOME = (
    "Welcome to After Hours Quotes. I'm here to help you get a first look at coverage. "
    "Tell me what you need, in your own words. We cover all 50 states and Washington, D.C. "
    "You can share details in any order, ask questions, or change something after I put a quote together.\n\n"
    "When you want a price, just ask. "
    "If you're trying this out, 555-123-4001 with ZIP code 90210 in California is a sample customer."
)

VOICE_WELCOME = (
    "Hi, I'm the After Hours quote assistant. "
    "Talk to me the way you would talk to a person. "
    "Tell me what coverage you need, and I'll ask if I'm missing anything. "
    "What can I help you with?"
)


def create_chat(channel: str = "web_chat") -> ChatSession:
    if channel not in ("web_chat", "voice"):
        raise ValueError(f"Unsupported channel: {channel}")
    chat = ChatSession(session_id=new_session_id(), channel=channel)
    welcome = VOICE_WELCOME if channel == "voice" else TEXT_WELCOME
    chat.messages.append({"role": "assistant", "content": welcome})
    get_store().save(chat)
    return chat


def get_chat(session_id: str) -> ChatSession | None:
    return get_store().load(session_id)


def _build_call_session(chat: ChatSession) -> CallSession:
    utterances: list[CallerUtterance] = []
    turn = 0
    if chat.insurance_need:
        utterances.append(
            CallerUtterance(turn=turn, text=chat.insurance_need, confidence=0.98)
        )
        turn += 1
    if chat.quote_details:
        utterances.append(
            CallerUtterance(turn=turn, text=chat.quote_details, confidence=0.96)
        )

    return CallSession(
        session_id=f"web-{chat.session_id[:8]}-r{_next_quote_revision(chat)}",
        caller_phone=chat.phone or "",
        channel=CallChannel.VOICE if chat.channel == "voice" else CallChannel.WEB_CHAT,
        language="en-US",
        utterances=utterances,
        intent=Intent.NEW_QUOTE,
        intent_confidence=1.0,
        quote_only=True,
        caller_profile=CallerProfile(
            zip_code=chat.zip_code,
            state=chat.state,
        ),
    )


def _build_pipeline_payload(result: IVRState) -> dict[str, Any]:
    """The customer's view of a finished run. Anything not listed here stays on the server.

    The price is included only when compliance passed.
    """

    session = result.session
    approved = session.compliance is not None and session.compliance.compliance_passed
    payload: dict[str, Any] = {
        "status": session.status.value,
        "quote": None,
        "disclosures": [],
        "handoff": None,
    }
    if session.quote and session.compliance and approved:
        payload["quote"] = {
            "monthly": session.quote.quote_amount_monthly,
            "annual": session.quote.quote_amount_annual,
            "summary": session.quote.coverage_summary,
            "product_line": session.quote.product_line.value,
            "premium_basis": session.quote.premium_basis,
        }
        payload["disclosures"] = [d.model_dump() for d in session.compliance.disclosures]
    if session.handoff:
        payload["handoff"] = {
            "queue": session.handoff.recommended_queue.value,
            "on_hold": session.handoff.on_hold,
            "transfer_phone": session.handoff.transfer_phone,
        }
    return payload


def run_pipeline_for_chat(chat: ChatSession) -> dict[str, Any]:
    """Run the quote pipeline. Raises LLMError when no trustworthy result exists."""

    if not azure_llm_enabled():
        raise LLMUnavailable(get_llm_unavailable_reason() or "Azure OpenAI is not available.")
    started = time.monotonic()
    result = run_session(build_initial_state(_build_call_session(chat)))
    payload = _build_pipeline_payload(result)
    summary = present_pipeline_result(payload, state=result)
    payload["customer_summary"] = summary.model_dump(mode="json")
    payload["customer_reply"] = format_customer_reply(summary)
    payload["quote_revision"] = _next_quote_revision(chat)
    logger.info(
        "quote finished",
        extra={
            "fields": {
                "status": payload["status"],
                "priced": payload["quote"] is not None,
                "model_calls": len(result.llm_usage),
                "tokens": sum(u.total_tokens for u in result.llm_usage),
                "duration_ms": int((time.monotonic() - started) * 1000),
            }
        },
    )
    return payload


def speak_money(amount: float) -> str:
    """Say a dollar amount so text-to-speech does not read the decimal point."""

    cents_total = int(round(float(amount) * 100))
    dollars, cents = divmod(abs(cents_total), 100)
    dollar_unit = "dollar" if dollars == 1 else "dollars"
    if cents == 0:
        spoken = f"{dollars} {dollar_unit}"
    else:
        cent_unit = "cent" if cents == 1 else "cents"
        spoken = f"{dollars} {dollar_unit} and {cents} {cent_unit}"
    if cents_total < 0:
        return f"negative {spoken}"
    return spoken


def _spoken_sentences(text: str, limit: int = 2) -> str:
    cleaned = re.sub(r"\s+", " ", text or "").strip()
    cleaned = re.sub(r"[*_`#]", "", cleaned)
    parts = re.findall(r"[^.!?]+[.!?]+|[^.!?]+$", cleaned)
    kept = [part.strip() for part in parts if part.strip()][:limit]
    return " ".join(kept)


def spoken_quote_reply(result: dict[str, Any]) -> str:
    """Short spoken summary of a finished quote pass."""

    summary = result.get("customer_summary") or {}
    quote = result.get("quote") or {}
    handoff = result.get("handoff") or {}
    headline = _spoken_sentences(str(summary.get("headline") or "Your quote is ready."), 1)
    if quote:
        monthly = float(quote.get("monthly") or 0)
        if quote.get("premium_basis") == "term":
            price = f"The estimated one-time premium is {speak_money(monthly)}."
        else:
            annual = float(quote.get("annual") or 0)
            price = (
                f"The estimated premium is {speak_money(monthly)} a month, "
                f"or {speak_money(annual)} a year."
            )
        detail = _spoken_sentences(str(summary.get("body") or quote.get("summary") or ""), 1)
        disclosure_note = (
            "Your state's required disclosures are written under the estimate on this page. "
            if result.get("disclosures")
            else ""
        )
        return re.sub(
            r"\s+",
            " ",
            (
                f"{headline} {price} {detail} "
                "This is a preliminary estimate, not a final offer. "
                f"{disclosure_note}You can change any detail and ask me to run it again."
            ),
        ).strip()
    if handoff:
        if handoff.get("on_hold"):
            return HOLD_MESSAGE
        return NO_PRICE_REPLY
    return (
        "I couldn't finish a priced quote just now. "
        "You can keep talking, and we can try again."
    )


NO_PRICE_REPLY = (
    "I can't give you a price for this online. "
    "A licensed agent can help. Would you like me to connect you?"
)
UNAVAILABLE_REPLY = "I can't reach the quote assistant right now. Please try again in a moment."


def handle_user_message(
    chat: ChatSession,
    text: str,
    *,
    channel: str | None = None,
) -> dict[str, Any]:
    """Run one open-ended agent turn. Quote pipeline runs separately when pending."""

    if channel in ("web_chat", "voice"):
        chat.channel = channel
    text = (text or "").strip()
    chat.messages.append({"role": "user", "content": text})
    if wants_human_agent(text) or agrees_to_human_offer(text, _previous_assistant(chat)):
        return _hold_for_human(chat)

    pipeline_pending = False
    try:
        turn = run_conversation_agent(chat)
        _apply_turn(chat, turn)
        if turn.request_human or promises_human_handoff(turn.reply):
            return _hold_for_human(chat)
        reply = turn.reply
        if _states_unpriced_amount(chat, reply):
            logger.warning("replaced a reply that stated a price no quote supports")
            reply = "I can only give you a price by running a quote. Would you like me to do that?"
        if turn.run_pipeline:
            missing = _missing_quote_fields(chat)
            if missing:
                if chat.channel == "voice":
                    reply = (
                        "I can price that once I have your "
                        f"{', '.join(missing)}. You can say them in any order."
                    )
                else:
                    reply = (
                        f"I can prepare that quote once I have your {', '.join(missing)}. "
                        "You can send those details in any order."
                    )
            else:
                pipeline_pending = True
    except LLMError as exc:
        # Forget the unanswered turn so a retry does not leave the message in twice.
        chat.messages.pop()
        logger.warning("conversation turn failed: %s", exc)
        return _chat_payload(chat, UNAVAILABLE_REPLY)

    chat.messages.append({"role": "assistant", "content": reply})
    return _chat_payload(chat, reply, pipeline_pending=pipeline_pending)


_PRICE = re.compile(
    r"\$\s?(\d[\d,]*(?:\.\d+)?)\s*(?:/|a\s|per\s|each\s|every\s)\s*(?:mo\b|month|yr\b|year)",
    re.IGNORECASE,
)


def _states_unpriced_amount(chat: ChatSession, reply: str) -> bool:
    """True when chat copy quotes a premium that no finished quote or customer message contains."""

    stated = {float(m.replace(",", "")) for m in _PRICE.findall(reply)}
    quotes = [r.get("quote") or {} for r in [*chat.quote_history, chat.pipeline_result or {}]]
    known = {float(q[key]) for q in quotes for key in ("monthly", "annual") if key in q}
    said = " ".join(m["content"] for m in chat.messages if m["role"] == "user")
    known |= {float(m.replace(",", "").rstrip(".")) for m in re.findall(r"\d[\d,]*(?:\.\d+)?", said)}
    return bool(stated - known)


def run_pending_quote(chat: ChatSession) -> dict[str, Any]:
    """Run the Sales IVR quote pipeline after the conversation agent has queued a pass."""

    missing = _missing_quote_fields(chat)
    if missing:
        reply = (
            f"I can prepare that quote once I have your {', '.join(missing)}. "
            "You can send those details in any order."
        )
        chat.messages.append({"role": "assistant", "content": reply})
        return _chat_payload(chat, reply)

    previous_result = chat.pipeline_result
    try:
        updated_result = run_pipeline_for_chat(chat)
    except LLMError as exc:
        logger.warning("quote failed: %s", exc)
        reply = "I couldn't price that just now. Your details are saved, so please ask me again in a moment."
        chat.messages.append({"role": "assistant", "content": reply})
        return _chat_payload(chat, reply)
    if previous_result is not None:
        chat.quote_history.append(previous_result)
    chat.pipeline_result = updated_result
    # Keep chat history short; the right-hand panel owns the full customer summary.
    if chat.channel == "voice":
        reply = spoken_quote_reply(updated_result)
    elif updated_result.get("quote"):
        reply = "Your quote is ready. The summary is on the right."
    elif (updated_result.get("handoff") or {}).get("on_hold"):
        reply = HOLD_MESSAGE
    else:
        reply = NO_PRICE_REPLY
    chat.messages.append({"role": "assistant", "content": reply})
    handoff = updated_result.get("handoff") or {}
    transfer = human_transfer_payload() if handoff.get("on_hold") and handoff.get("transfer_phone") else None
    return _chat_payload(
        chat,
        reply,
        step="on_hold" if transfer else chat.step,
        quote_ready=transfer is None and bool(updated_result.get("quote")),
        transfer=transfer,
        result=chat.pipeline_result,
        quote_revision=len(chat.quote_history) + 1,
    )


def _previous_assistant(chat: ChatSession) -> str:
    for item in reversed(chat.messages[:-1]):
        if item["role"] == "assistant":
            return item["content"]
    return ""


def _hold_for_human(chat: ChatSession, reply: str | None = None) -> dict[str, Any]:
    """Stop the automated IVR, announce hold, and hand back a number to dial."""

    spoken = HOLD_MESSAGE if chat.channel == "voice" else (reply or "").strip() or HOLD_MESSAGE
    if "hold" not in spoken.lower():
        spoken = HOLD_MESSAGE
    chat.messages.append({"role": "assistant", "content": spoken})
    return _chat_payload(chat, spoken, step="on_hold", transfer=human_transfer_payload())


def _chat_payload(
    chat: ChatSession,
    reply: str,
    *,
    pipeline_pending: bool = False,
    step: str | None = None,
    quote_ready: bool = False,
    transfer: dict[str, Any] | None = None,
    result: dict[str, Any] | None = None,
    quote_revision: int | None = None,
) -> dict[str, Any]:
    if step is None:
        step = "preparing_quote" if pipeline_pending else chat.step
    if quote_revision is None:
        quote_revision = len(chat.quote_history) + (1 if chat.pipeline_result else 0)
    return {
        "session_id": chat.session_id,
        "reply": reply,
        "step": step,
        "done": False,
        "quote_ready": quote_ready,
        "pipeline_pending": pipeline_pending,
        "quote_revision": quote_revision,
        "context": chat.context(),
        "result": result,
        "transfer": transfer,
    }
