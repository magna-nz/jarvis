"""Conversations in progress, kept in memory.

A session ties follow-up utterances to the same conversation. It is forgotten
after a short idle period (SPEC.md, section 5.1). Nothing is written to disk:
a restart forgets every conversation, which is acceptable for something that
would have expired in minutes anyway.
"""

import asyncio
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field

from .llm import Message


@dataclass
class Session:
    id: str
    last_used: float
    # Past exchanges, oldest first: user, assistant, user, assistant, ...
    history: list[Message] = field(default_factory=list)
    # One turn at a time per session, so two requests cannot interleave.
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class SessionStore:
    def __init__(
        self,
        *,
        idle_seconds: float,
        max_exchanges: int,
        max_count: int,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._idle_seconds = idle_seconds
        self._max_exchanges = max_exchanges
        self._max_count = max_count
        self._clock = clock
        self._sessions: dict[str, Session] = {}

    def __len__(self) -> int:
        return len(self._sessions)

    def open(self, session_id: str | None) -> Session:
        """The session with this id, or a new one.

        A new one is made when no id is given, when the id is unknown, and
        when the session it named has expired. An expired or unknown id is
        kept, so the caller's id stays stable; only the history starts afresh.
        """
        now = self._clock()
        self._drop_expired(now)
        session = self._sessions.get(session_id) if session_id else None
        if session is None:
            session = Session(id=session_id or uuid.uuid4().hex, last_used=now)
            self._make_room()
            self._sessions[session.id] = session
        session.last_used = now
        return session

    def record(self, session: Session, user_text: str, reply: str) -> None:
        """Adds one finished exchange and trims the oldest beyond the limit."""
        session.history.append({"role": "user", "content": user_text})
        session.history.append({"role": "assistant", "content": reply})
        excess = len(session.history) - 2 * self._max_exchanges
        if excess > 0:
            del session.history[:excess]
        session.last_used = self._clock()

    def _drop_expired(self, now: float) -> None:
        expired = [
            session_id
            for session_id, session in self._sessions.items()
            # A session in the middle of a turn is in use, however long the
            # LLM is taking.
            if now - session.last_used >= self._idle_seconds and not session.lock.locked()
        ]
        for session_id in expired:
            del self._sessions[session_id]

    def _make_room(self) -> None:
        while len(self._sessions) >= self._max_count:
            idle = [s for s in self._sessions.values() if not s.lock.locked()]
            if not idle:
                return
            oldest = min(idle, key=lambda s: s.last_used)
            del self._sessions[oldest.id]
