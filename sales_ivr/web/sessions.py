"""Chat session storage: in memory for one process, Redis (REDIS_URL) for several.

Both expire idle chats, and both hand out a per-session lock so two requests for the same
chat cannot interleave their changes.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from typing import Any, Protocol

from sales_ivr.errors import SessionBusy, StoreUnavailable

SESSION_TTL_SECONDS = 2 * 60 * 60
MAX_MEMORY_SESSIONS = 5_000
LOCK_WAIT_SECONDS = 2.0
# Longer than the quote deadline plus its last model call, so a live request keeps its lock.
LOCK_HOLD_SECONDS = 240.0


@dataclass
class ChatSession:
    session_id: str
    channel: str = "web_chat"
    phone: str | None = None
    state: str | None = None
    zip_code: str | None = None
    insurance_need: str | None = None
    quote_details: str | None = None
    messages: list[dict[str, str]] = field(default_factory=list)
    pipeline_result: dict[str, Any] | None = None
    quote_history: list[dict[str, Any]] = field(default_factory=list)
    quotes_requested: int = 0

    @property
    def step(self) -> str:
        """Compatibility field for API clients; the chat no longer has scripted steps."""

        return "quote_ready" if (self.pipeline_result or {}).get("quote") else "agent_online"

    def context(self) -> dict[str, Any]:
        return {
            "phone": self.phone,
            "state": self.state,
            "zip_code": self.zip_code,
            "insurance_need": self.insurance_need,
            "quote_details": self.quote_details,
            "has_quote": bool((self.pipeline_result or {}).get("quote")),
            "quote_revision": len(self.quote_history) + (1 if self.pipeline_result else 0),
            "current_quote": (self.pipeline_result or {}).get("quote"),
        }


class SessionStore(Protocol):
    def load(self, session_id: str) -> ChatSession | None: ...
    def save(self, chat: ChatSession) -> None: ...
    def lock(self, session_id: str) -> Any: ...
    def hit(self, key: str, window_seconds: int) -> int: ...
    def ping(self) -> None: ...


class MemoryStore:
    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._chats: dict[str, tuple[float, ChatSession]] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._hits: dict[str, tuple[float, int]] = {}

    def load(self, session_id: str) -> ChatSession | None:
        with self._guard:
            entry = self._chats.get(session_id)
            if entry is None or entry[0] < time.monotonic():
                return None
            return entry[1]

    def save(self, chat: ChatSession) -> None:
        now = time.monotonic()
        with self._guard:
            # Re-inserting keeps the dict ordered from least to most recently used.
            self._chats.pop(chat.session_id, None)
            self._chats[chat.session_id] = (now + SESSION_TTL_SECONDS, chat)
            while self._chats:
                oldest = next(iter(self._chats))
                if self._chats[oldest][0] >= now and len(self._chats) <= MAX_MEMORY_SESSIONS:
                    break
                del self._chats[oldest]
                self._locks.pop(oldest, None)

    @contextmanager
    def lock(self, session_id: str) -> Iterator[None]:
        with self._guard:
            if session_id not in self._chats:
                lock = threading.Lock()  # unknown chat: nothing to protect or remember
            else:
                lock = self._locks.setdefault(session_id, threading.Lock())
        if not lock.acquire(timeout=LOCK_WAIT_SECONDS):
            raise SessionBusy(session_id)
        try:
            yield
        finally:
            lock.release()

    def hit(self, key: str, window_seconds: int) -> int:
        now = time.monotonic()
        with self._guard:
            if len(self._hits) > 10_000:
                self._hits = {k: v for k, v in self._hits.items() if v[0] > now}
            ends, count = self._hits.get(key, (0.0, 0))
            if ends <= now:
                ends, count = now + window_seconds, 0
            self._hits[key] = (ends, count + 1)
            return count + 1

    def ping(self) -> None:
        return None


class RedisStore:
    def __init__(self, client: Any) -> None:
        self._redis = client

    @contextmanager
    def _errors(self) -> Iterator[None]:
        import redis

        try:
            yield
        except redis.exceptions.ConnectionError as exc:
            raise StoreUnavailable("Session store is unreachable.") from exc
        except redis.exceptions.TimeoutError as exc:
            raise StoreUnavailable("Session store timed out.") from exc

    def load(self, session_id: str) -> ChatSession | None:
        with self._errors():
            raw = self._redis.get(f"chat:{session_id}")
        return ChatSession(**json.loads(raw)) if raw else None

    def save(self, chat: ChatSession) -> None:
        with self._errors():
            self._redis.set(
                f"chat:{chat.session_id}", json.dumps(asdict(chat)), ex=SESSION_TTL_SECONDS
            )

    @contextmanager
    def lock(self, session_id: str) -> Iterator[None]:
        import redis

        lock = self._redis.lock(
            f"lock:{session_id}", timeout=LOCK_HOLD_SECONDS, blocking_timeout=LOCK_WAIT_SECONDS
        )
        with self._errors():
            acquired = lock.acquire()
        if not acquired:
            raise SessionBusy(session_id)
        try:
            yield
        finally:
            try:
                with self._errors():
                    lock.release()
            except (redis.exceptions.LockError, StoreUnavailable):
                pass  # it expires on its own

    def hit(self, key: str, window_seconds: int) -> int:
        bucket = f"hits:{key}:{int(time.time() // window_seconds)}"
        with self._errors():
            pipe = self._redis.pipeline()
            pipe.incr(bucket)
            pipe.expire(bucket, window_seconds)
            return int(pipe.execute()[0])

    def ping(self) -> None:
        with self._errors():
            self._redis.ping()


@lru_cache(maxsize=1)
def get_store() -> SessionStore:
    url = os.environ.get("REDIS_URL", "").strip()
    if not url:
        return MemoryStore()
    import redis

    return RedisStore(
        redis.Redis.from_url(
            url, decode_responses=True, socket_timeout=3, socket_connect_timeout=3
        )
    )


def new_session_id() -> str:
    return str(uuid.uuid4())
