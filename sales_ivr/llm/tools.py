"""Read-only tools that LLM agents can call.

Customer records, premiums and compliance are not here on purpose: code looks those up
and decides on them, so a prompt cannot reach another customer's data or set a price.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from typing import Any

from sales_ivr.catalog.loader import filter_by_line, filter_by_state
from sales_ivr.models.enums import ProductLine
from sales_ivr.runtime import get_catalog, get_objection_corpus

ToolHandler = Callable[[dict[str, Any], str | None], str]

_SPECS: dict[str, dict[str, Any]] = {
    "list_products": {
        "description": (
            "List the insurance products offered in the caller's state. "
            "Pass product_line whenever you know it."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "product_line": {"type": "string", "enum": [p.value for p in ProductLine]},
            },
        },
    },
    "load_objection_playbook": {
        "description": "Load objection-handling playbook text for price, coverage, or competitor.",
        "parameters": {
            "type": "object",
            "properties": {
                "objection_type": {"type": "string", "enum": ["price", "coverage", "competitor"]}
            },
            "required": ["objection_type"],
        },
    },
}


def tool_specs(names: Sequence[str]) -> list[dict[str, Any]]:
    return [{"type": "function", "function": {"name": n, **_SPECS[n]}} for n in names]


def _list_products(args: dict[str, Any], state: str | None) -> str:
    if state is None:
        return json.dumps({"error": "The caller's state is unknown, so no product can be offered."})
    products = filter_by_state(list(get_catalog()), state)
    line = args.get("product_line")
    if line:
        products = filter_by_line(products, ProductLine(line))
    return json.dumps(
        [
            {
                "product_id": p.product_id,
                "product_line": p.product_line.value,
                "name": p.name,
                "description": p.description,
                "min_age": p.min_age,
                "premium_basis": p.premium_basis,
                "tiers": [t.model_dump() for t in p.tiers],
                "required_factors": p.required_factors,
            }
            for p in products
        ]
    )


def _load_objection_playbook(args: dict[str, Any], _state: str | None) -> str:
    key = args.get("objection_type", "price")
    return json.dumps({"objection_type": key, "playbook": get_objection_corpus().get(key, "")})


HANDLERS: dict[str, ToolHandler] = {
    "list_products": _list_products,
    "load_objection_playbook": _load_objection_playbook,
}


def run_tool(
    name: str, arguments_json: str, *, allowed: Sequence[str], state: str | None = None
) -> str:
    if name not in allowed or name not in HANDLERS:
        return json.dumps({"error": f"Tool not available: {name}"})
    try:
        args = json.loads(arguments_json or "{}")
        return HANDLERS[name](args, state)
    except Exception as exc:  # noqa: BLE001 — surface tool errors to the agent
        return json.dumps({"error": str(exc)})
