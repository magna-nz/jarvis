"""One turn: what was said goes in, what to say comes out (SPEC.md, 4.2).

Tools are not called yet; that is the next component. The loop is written so
that they slot in between the LLM call and the reply.
"""

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from .llm import LLM, LLMError, Message
from .prompt import build_system_prompt
from .sessions import SessionStore

log = logging.getLogger(__name__)

# Reasoning some models emit before their answer. It is never spoken.
_THINKING = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)


@dataclass(frozen=True)
class TurnResult:
    reply: str
    session_id: str
    # Asks the puck to reopen the microphone for an answer to a question
    # Jarvis just asked. Nothing asks questions yet, so it is always false.
    continue_listening: bool = False


def clean_reply(raw: str) -> str:
    """The text to speak: the model's answer without its reasoning."""
    text = _THINKING.sub("", raw)
    # A reasoning block cut off before it closed leaves nothing worth saying.
    if "<think>" in text.lower():
        text = text[: text.lower().index("<think>")]
    return " ".join(text.split())


class Orchestrator:
    def __init__(
        self,
        llm: LLM,
        sessions: SessionStore,
        *,
        now: Callable[[], datetime] = datetime.now,
    ) -> None:
        self._llm = llm
        self._sessions = sessions
        self._now = now

    async def converse(
        self, text: str, *, session_id: str | None = None, room: str | None = None
    ) -> TurnResult:
        """Answers one utterance. Raises LLMError if the LLM cannot.

        A failed turn leaves the session's history as it was, so the person
        can simply ask again.
        """
        session = self._sessions.open(session_id)
        async with session.lock:
            messages: list[Message] = [
                {"role": "system", "content": build_system_prompt(room=room, now=self._now())},
                *session.history,
                {"role": "user", "content": text},
            ]
            reply = clean_reply(await self._llm.complete(messages))
            if not reply:
                raise LLMError("the LLM's answer had nothing to say once its reasoning was removed")
            self._sessions.record(session, text, reply)
        log.info(
            "turn session=%s room=%s exchanges=%d", session.id, room, len(session.history) // 2
        )
        return TurnResult(reply=reply, session_id=session.id)
