"""CustomerPresentationAgent — turns pipeline JSON into customer-facing copy."""

from __future__ import annotations

import logging
import re
from typing import Any

from pydantic import BaseModel, Field

from sales_ivr.compliance.gate import prohibited_phrases_in
from sales_ivr.compliance.loader import load_state_compliance
from sales_ivr.errors import LLMError
from sales_ivr.llm import run_structured_agent
from sales_ivr.models import IVRState
from sales_ivr.runtime import get_compliance_dir

logger = logging.getLogger(__name__)


class CustomerFacingSummary(BaseModel):
    """What a customer should see after the quote pipeline finishes."""

    headline: str
    body: str = Field(description="Plain-language summary for the customer (2–5 short paragraphs).")
    highlights: list[str] = Field(default_factory=list)
    next_steps: list[str] = Field(default_factory=list)
    disclaimer: str = (
        "This is a preliminary, non-binding estimate. Final rates depend on "
        "underwriting, eligibility, and state requirements."
    )


SYSTEM = """You are CustomerPresentationAgent for After Hours Quotes.
Your job: rewrite internal Sales IVR pipeline JSON into clear, friendly copy
a retail insurance customer would want to read.

Rules:
- Speak directly to the customer ("you"), the way a helpful person would. No em dashes or en dashes.
- Never mention agents, pipelines, tokens, LLM calls, audit trails, or internal node names.
- If a quote exists and premium_basis is "term", lead with the one-time premium. Otherwise lead with the monthly and annual price and what is covered.
- If this is a handoff (claims/billing/speak-to-agent), explain who will help next and what to expect.
- If handoff.on_hold is true, tell the customer to use the call button to reach an agent at handoff.transfer_phone.
- If there is no quote, say an agent can help. Never suggest a price.
- Only use dollar amounts that appear in the quote. Never round or recalculate them.
- Keep body to 2–5 short paragraphs. Highlights should be 2–5 crisp bullets.
- Include a short non-binding disclaimer.
- Return ONLY JSON matching the schema.
"""


_AMOUNT = re.compile(r"\$\s?(\d[\d,]*(?:\.\d+)?)")


def _amounts(text: str) -> set[float]:
    return {float(match.replace(",", "")) for match in _AMOUNT.findall(text)}


def _problem_with(
    summary: CustomerFacingSummary, payload: dict[str, Any], state: IVRState
) -> str | None:
    """Why the model's copy cannot be shown, or None. It may explain a quote, not change it."""

    copy = format_customer_reply(summary)
    quote = payload.get("quote") or {}
    allowed = _amounts(str(quote.get("summary") or ""))
    allowed |= {float(quote[key]) for key in ("monthly", "annual") if key in quote}
    if _amounts(copy) - allowed:
        return "states an amount that is not in the quote"
    home = state.session.caller_profile.state
    if home and prohibited_phrases_in(load_state_compliance(get_compliance_dir(), home), [copy]):
        return "uses a prohibited phrase"
    return None


def present_pipeline_result(
    pipeline_payload: dict[str, Any],
    *,
    state: IVRState,
) -> CustomerFacingSummary:
    """Customer copy from the model, or fixed copy when the model fails or oversteps."""

    try:
        summary = run_structured_agent(
            agent_name="CustomerPresentationAgent",
            system_prompt=SYSTEM,
            user_payload={
                key: pipeline_payload.get(key) for key in ("status", "quote", "handoff")
            },
            output_model=CustomerFacingSummary,
            state=state,
            use_capable_model=True,
        )
        problem = _problem_with(summary, pipeline_payload, state)
    except LLMError as exc:
        problem = str(exc)
    if problem:
        logger.warning("using fixed quote copy: %s", problem)
        return fallback_customer_summary(pipeline_payload)
    return summary


def fallback_customer_summary(pipeline_payload: dict[str, Any]) -> CustomerFacingSummary:
    """Deterministic copy if the presentation agent fails."""

    quote = pipeline_payload.get("quote")
    handoff = pipeline_payload.get("handoff")
    if quote:
        monthly = float(quote.get("monthly") or 0)
        annual = float(quote.get("annual") or 0)
        summary = quote.get("summary") or "coverage tailored to your answers"
        if quote.get("premium_basis") == "term":
            return CustomerFacingSummary(
                headline="Your estimate is ready",
                body=(
                    f"Thanks for chatting with After Hours Quotes. Based on what you shared, "
                    f"your estimated one-time premium is ${monthly:.2f}.\n\n"
                    f"This estimate covers: {summary}. "
                    "A licensed specialist can confirm eligibility and finalize your options."
                ),
                highlights=[
                    f"${monthly:.2f} estimated one-time premium",
                ],
                next_steps=[
                    "Review the estimate and coverage highlights below.",
                    "Reply or call us when you are ready to bind a policy.",
                    "Ask any questions about deductibles, discounts, or other products.",
                ],
            )
        return CustomerFacingSummary(
            headline="Your estimate is ready",
            body=(
                f"Thanks for chatting with After Hours Quotes. Based on what you shared, "
                f"your estimated premium is ${monthly:.2f} per month "
                f"(${annual:.2f} per year).\n\n"
                f"This estimate covers: {summary}. "
                "A licensed specialist can confirm eligibility and finalize your options."
            ),
            highlights=[
                f"${monthly:.2f}/month estimated premium",
                f"${annual:.2f}/year estimated premium",
            ],
            next_steps=[
                "Review the estimate and coverage highlights below.",
                "Reply or call us when you are ready to bind a policy.",
                "Ask any questions about deductibles, discounts, or other products.",
            ],
        )
    if handoff:
        queue = handoff.get("queue") or "service"
        if handoff.get("on_hold"):
            phone = handoff.get("transfer_phone") or "a specialist"
            return CustomerFacingSummary(
                headline="Please hold while we connect you",
                body=(
                    "Please hold for an agent. "
                    f"Tap the call button to reach a person at {phone}."
                ),
                highlights=[
                    "Status: on hold",
                    f"Connecting to: {phone}",
                ],
                next_steps=["Tap the call button when you are ready."],
            )
        return CustomerFacingSummary(
            headline="A licensed agent can help with this",
            body=(
                f"Thanks for reaching out to After Hours Quotes. Based on your request, "
                f"our {queue} team is the right place to continue.\n\n"
                "Ask me to connect you whenever you're ready."
            ),
            highlights=[
                f"Best team: {queue}",
            ],
            next_steps=[
                "Have your policy or claim details ready if you have them.",
            ],
        )
    return CustomerFacingSummary(
        headline="Thanks for contacting After Hours Quotes",
        body=(
            "We've finished reviewing your request. "
            "A team member can help with next steps if you still need assistance."
        ),
        highlights=[],
        next_steps=["Start a new chat anytime for another quote."],
    )


def format_customer_reply(summary: CustomerFacingSummary) -> str:
    parts = [summary.headline, "", summary.body]
    if summary.highlights:
        parts.append("")
        parts.append("Highlights:")
        parts.extend(f"• {item}" for item in summary.highlights)
    if summary.next_steps:
        parts.append("")
        parts.append("Next steps:")
        parts.extend(f"• {item}" for item in summary.next_steps)
    if summary.disclaimer:
        parts.append("")
        parts.append(summary.disclaimer)
    return "\n".join(parts).strip()
