"""Request limits. They cap model spend first and slow down single abusive clients second."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass

from fastapi import HTTPException, Request

from sales_ivr.web.sessions import get_store


@dataclass(frozen=True)
class Limit:
    name: str
    window_seconds: int
    everyone: int
    per_client: int


START = Limit("start", 60, everyone=120, per_client=10)
MESSAGE = Limit("message", 60, everyone=300, per_client=40)
QUOTE = Limit("quote", 3600, everyone=200, per_client=20)
ADMIN = Limit("admin", 60, everyone=30, per_client=15)
ADMIN_FAILURE = Limit("admin-failure", 900, everyone=20, per_client=5)

MAX_QUOTES_PER_CHAT = 20


def client_key(request: Request) -> str | None:
    """Hashed visitor address, or None when only the proxy's address is known.

    CLIENT_IP_HEADER must name a header the proxy always overwrites (for example
    CF-Connecting-IP). Without it every visitor can look like the load balancer, and a
    per-client limit would lock out everybody at once, so only the shared limit applies.
    """

    header = os.environ.get("CLIENT_IP_HEADER", "").strip()
    address = request.headers.get(header, "").strip() if header else ""
    return hashlib.sha256(address.encode()).hexdigest()[:16] if address else None


def enforce(limit: Limit, request: Request) -> None:
    store = get_store()
    client = client_key(request)
    if client and store.hit(f"{limit.name}:{client}", limit.window_seconds) > limit.per_client:
        raise _too_many(limit)
    if store.hit(f"{limit.name}:all", limit.window_seconds) > limit.everyone:
        raise _too_many(limit)


def _too_many(limit: Limit) -> HTTPException:
    return HTTPException(
        status_code=429,
        detail="Too many requests right now. Please try again shortly.",
        headers={"Retry-After": str(limit.window_seconds)},
    )
