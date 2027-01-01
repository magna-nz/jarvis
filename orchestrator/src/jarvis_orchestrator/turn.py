"""One turn: what was said goes in, what to say comes out (SPEC.md, 4.2).

The LLM may ask for tools on the way: each is run, its result goes back to
the LLM, and that repeats until the LLM answers in words.
"""

import asyncio
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .llm import LLM, LLMError, LLMUnavailable, Message
from .prompt import build_system_prompt
from .sessions import SessionStore
from .tools import Tools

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
        tools: Tools | None = None,
        max_tool_calls: int = 5,
        turn_timeout_seconds: float = 120.0,
        now: Callable[[], datetime] = datetime.now,
    ) -> None:
        self._llm = llm
        self._sessions = sessions
        self._tools = tools
        self._max_tool_calls = max_tool_calls
        self._turn_timeout_seconds = turn_timeout_seconds
        self._now = now

    async def converse(
        self, text: str, *, session_id: str | None = None, room: str | None = None
    ) -> TurnResult:
        """Answers one utterance. Raises LLMError if the LLM cannot, and
        SessionsFull if there is no room for another conversation.

        A failed turn leaves the session's history as it was, so the person
        can simply ask again.
        """
        try:
            # Each LLM call and each tool call has its own limit; this one is
            # on the whole request, waiting for the session's turn included.
            async with (
                asyncio.timeout(self._turn_timeout_seconds) as deadline,
                self._sessions.use(session_id) as session,
            ):
                # The tools are fixed here for the whole turn: what the LLM is
                # shown is exactly what its calls can reach.
                tools = self._snapshot()
                specs = tools.specs() if tools else []
                system = build_system_prompt(room=room, now=self._now(), has_tools=bool(specs))
                messages: list[Message] = [
                    {"role": "system", "content": system},
                    *session.history,
                    {"role": "user", "content": text},
                ]
                reply, calls_made = await self._run(messages, specs, tools, room)
                if deadline.expired():
                    # Something refused to stop when told to and answered
                    # late. The caller has been given up on, so this is not
                    # an answer anyone heard.
                    raise TimeoutError
                # Only what was said and what was answered is remembered. The
                # tool traffic in between is not needed to follow the
                # conversation.
                self._sessions.record(session, text, reply)
        except TimeoutError as error:
            raise LLMUnavailable(
                f"the request took longer than {self._turn_timeout_seconds:g} seconds"
            ) from error
        log.info(
            "turn session=%s room=%s exchanges=%d tool_calls=%d",
            session.id,
            room,
            len(session.history) // 2,
            calls_made,
        )
        return TurnResult(reply=reply, session_id=session.id)

    def _snapshot(self) -> Tools | None:
        if self._tools is None:
            return None
        snapshot = getattr(self._tools, "snapshot", None)
        return snapshot() if snapshot is not None else self._tools

    async def _run(
        self,
        messages: list[Message],
        specs: list[dict[str, Any]],
        tools: Tools | None,
        room: str | None,
    ) -> tuple[str, int]:
        """Asks the LLM, runs the tools it wants, and repeats until it answers
        in words. Returns the reply and how many tool calls were made."""
        calls_made = 0
        # A server may connect while the LLM is thinking. Only what was
        # offered at the start of the turn may be called in it.
        allowed = {spec["function"]["name"] for spec in specs}
        while True:
            # Once the limit is reached the tools are withdrawn, so the next
            # answer has to be words. Each round with tools makes at least one
            # call, so this loop runs at most max_tool_calls + 1 times.
            offered = specs if calls_made < self._max_tool_calls else []
            answer = await self._llm.complete(messages, offered or None)
            if not answer.tool_calls:
                reply = clean_reply(answer.content)
                if not reply:
                    raise LLMError(
                        "the LLM's answer had nothing to say once its reasoning was removed"
                    )
                return reply, calls_made
            if not offered or tools is None:
                raise LLMError("the LLM asked for a tool when none was offered")

            messages.append(answer.as_message())
            for call in answer.tool_calls:
                if calls_made >= self._max_tool_calls:
                    result = (
                        "Error: too many tool calls for one request. Answer with what you have."
                    )
                elif call.name not in allowed:
                    calls_made += 1
                    result = f"Error: there is no tool called {call.name[:80]!r}."
                else:
                    calls_made += 1
                    result = await tools.call(call.name, call.arguments, room=room)
                    log.info(
                        "tool call name=%s ok=%s", call.name[:80], not result.startswith("Error:")
                    )
                messages.append({"role": "tool", "tool_call_id": call.id, "content": result})
