"""Deterministic compliance decision. No model can turn a failure here into a pass."""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path

from sales_ivr.compliance.loader import StateCompliancePack, load_state_compliance
from sales_ivr.models.session import ComplianceResult, Disclosure


def _normalize(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def prohibited_phrases_in(pack: StateCompliancePack, texts: Iterable[str]) -> list[str]:
    """Prohibited phrases present in customer-facing text, ignoring case and punctuation."""

    haystack = " | ".join(_normalize(text) for text in texts)
    return [phrase for phrase in pack.prohibited_phrases if _normalize(phrase) in haystack]


def evaluate(compliance_dir: Path, state: str | None, texts: Iterable[str]) -> ComplianceResult:
    """Check customer-facing text and return the state's exact disclosures."""

    if state is None:
        return ComplianceResult(violations=["The caller's state is unknown."])
    try:
        pack = load_state_compliance(compliance_dir, state)
    except FileNotFoundError:
        return ComplianceResult(violations=[f"No compliance pack for {state}."])
    if not pack.disclosures:
        return ComplianceResult(violations=[f"The {state} pack has no disclosures."])

    violations = [f"Prohibited phrase: {p}" for p in prohibited_phrases_in(pack, texts)]
    return ComplianceResult(
        disclosures=[
            Disclosure(
                disclosure_id=d.disclosure_id,
                text=d.text,
                required=d.required_before_quote_acceptance,
            )
            for d in pack.disclosures
        ],
        disclosures_read=[d.disclosure_id for d in pack.disclosures],
        compliance_passed=not violations,
        violations=violations,
    )
