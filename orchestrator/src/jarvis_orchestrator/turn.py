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

# The tags some models put around their reasoning. It is never spoken.
_THINK_TAG = re.compile(r"<(/?)think>", re.IGNORECASE)


@dataclass(frozen=True)
class TurnResult:
    reply: str
    session_id: str
    # Asks the puck to reopen the microphone for an answer to a question
    # Jarvis just asked. Nothing asks questions yet, so it is always false.
    continue_listening: bool = False


def clean_reply(raw: str) -> str:
    """The text to speak: the model's answer without its reasoning.

    Keeps only what is outside every <think> block. Blocks may nest, a block
    that never closes hides everything after it, and a closing tag before any
    opening one means the opening was cut off, so everything before it goes.
    One pass over the text, whatever it holds.
    """
    kept: list[str] = []
    seen_block = False
    depth = 0
    position = 0
    for tag in _THINK_TAG.finditer(raw):
        if depth == 0:
            kept.append(raw[position : tag.start()])
        if tag.group(1):  # closing
            if depth > 0:
                depth -= 1
            elif not seen_block:
                kept.clear()
            # else: a spare closing tag after reasoning that was already
            # removed. What came before it is the answer, so it stays.
        else:
            seen_block = True
            depth += 1
        position = tag.end()
    if depth == 0:
        kept.append(raw[position:])
    return " ".join(" ".join(kept).split())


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
        """Answers one utterance. Raises LLMError if the LLM cannot, and
        SessionsFull if there is no room for another conversation.

        A failed turn leaves the session's history as it was, so the person
        can simply ask again.
        """
        async with self._sessions.use(session_id) as session:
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
