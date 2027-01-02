"""One turn: what was said goes in, what to say comes out (SPEC.md, 4.2).

The LLM may ask for tools on the way: each is run, its result goes back to
the LLM, and that repeats until the LLM answers in words.
"""

import asyncio
import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .llm import LLM, LLMError, LLMUnavailable, Message
from .prompt import build_system_prompt
from .sessions import SessionsFull, SessionStore
from .tools import Tools

log = logging.getLogger(__name__)

# The per-turn timing line has a logger of its own, so it can be sent
# somewhere else or switched off without touching the rest.
turn_log = logging.getLogger("jarvis_orchestrator.turns")

# The tags some models put around their reasoning. It is never spoken.
_THINK_TAG = re.compile(r"<(/?)think>", re.IGNORECASE)


def _ms(seconds: float) -> int:
    return max(0, round(seconds * 1000))


@dataclass(frozen=True)
class ToolTiming:
    name: str
    seconds: float
    ok: bool

    @property
    def ms(self) -> int:
        return _ms(self.seconds)


@dataclass
class Timings:
    """Where one turn's time went (SPEC.md, 7).

    Kept in seconds and rounded to milliseconds only when read, so many short
    stages add up to what they really took.
    """

    total: float = 0.0
    # Waiting for an earlier turn on the same session to finish.
    wait: float = 0.0
    llm: float = 0.0
    llm_calls: int = 0
    tools: list[ToolTiming] = field(default_factory=list)
    # What the turn is doing now, for the log if it is cut short.
    stage: str = "waiting for the conversation"

    @property
    def total_ms(self) -> int:
        return _ms(self.total)

    @property
    def wait_ms(self) -> int:
        return _ms(self.wait)

    @property
    def llm_ms(self) -> int:
        return _ms(self.llm)

    @property
    def tool_ms(self) -> int:
        return _ms(sum(tool.seconds for tool in self.tools))


class CallerGone(Exception):
    """The caller stopped waiting, and the turn noticed for itself: between
    two steps, where nothing had cancelled it."""


@dataclass(frozen=True)
class TurnResult:
    reply: str
    session_id: str
    # Asks the puck to reopen the microphone for an answer to a question
    # Jarvis just asked. Nothing asks questions yet, so it is always false.
    continue_listening: bool = False
    timings: Timings = field(default_factory=Timings)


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
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        self._llm = llm
        self._sessions = sessions
        self._tools = tools
        self._max_tool_calls = max_tool_calls
        self._turn_timeout_seconds = turn_timeout_seconds
        self._now = now
        self._clock = clock

    async def converse(
        self,
        text: str,
        *,
        session_id: str | None = None,
        room: str | None = None,
        caller_gone: Callable[[], bool] | None = None,
    ) -> TurnResult:
        """Answers one utterance. Raises LLMError if the LLM cannot, and
        SessionsFull if there is no room for another conversation.

        A failed turn leaves the session's history as it was, so the person
        can simply ask again. So does a cancelled one. `caller_gone` says
        whether the caller has stopped waiting: the turn looks before each
        call to the LLM and before it saves the answer, and raises
        CallerGone; cancelled from outside, it is what tells the log why.
        """
        started = self._read_clock()
        timings = Timings()
        facts: dict[str, Any] = {"session": session_id, "room": room, "text_chars": len(text)}
        outcome = "error"
        try:
            result = await self._converse(
                text, session_id, room, started, timings, facts, _never_raising(caller_gone)
            )
            outcome = "ok"
            return result
        except CallerGone:
            outcome = "cancelled"
            facts["cancelled_by"] = "caller"
            facts["stage"] = timings.stage
            raise
        except SessionsFull:
            outcome = "busy"
            raise
        except LLMUnavailable:
            outcome = "llm_unavailable"
            raise
        except LLMError:
            outcome = "llm_failed"
            raise
        except asyncio.CancelledError:
            outcome = "cancelled"
            facts["cancelled_by"] = "caller" if _never_raising(caller_gone)() else "service"
            facts["stage"] = timings.stage
            raise
        finally:
            # Measuring and logging must never change what the turn returns
            # or raises: a full disk is not a reason to lose an answer.
            try:
                timings.total = self._since(started)
                if not facts.get("held"):
                    # Given up on while still waiting for the session.
                    timings.wait = timings.total
                _log_turn(outcome, timings, facts)
            except Exception:  # noqa: BLE001, S110 - there is nowhere left to report it
                pass
            try:
                if facts.get("cancelled_by") == "caller":
                    _log_given_up(timings, facts)
            except Exception:  # noqa: BLE001, S110 - nor here
                pass

    def _read_clock(self) -> float | None:
        """The time now, or None if the clock cannot be read. Never raises:
        it is called where a turn is ending, and must not put an error of
        its own in the way."""
        try:
            return self._clock()
        except Exception:  # noqa: BLE001
            return None

    def _since(self, started: float | None) -> float:
        """Seconds since a reading; never negative, and 0 if either reading
        is missing, so a clock that failed once cannot invent a long time."""
        now = self._read_clock()
        if started is None or now is None:
            return 0.0
        return max(0.0, now - started)

    async def _converse(
        self,
        text: str,
        session_id: str | None,
        room: str | None,
        started: float | None,
        timings: Timings,
        facts: dict[str, Any],
        gone: Callable[[], bool],
    ) -> TurnResult:
        try:
            # Each LLM call and each tool call has its own limit; this one is
            # on the whole request, waiting for the session's turn included.
            async with (
                asyncio.timeout(self._turn_timeout_seconds) as deadline,
                self._sessions.use(session_id) as session,
            ):
                timings.wait = self._since(started)
                timings.stage = "starting"
                facts["held"] = True
                facts["session"] = session.id
                # The tools are fixed here for the whole turn: what the LLM is
                # shown is exactly what its calls can reach.
                tools = self._snapshot()
                # A call is put right from what was said, so the tools hear it.
                hearing = getattr(tools, "hearing", None)
                if hearing is not None:
                    tools = hearing(text)
                specs = tools.specs() if tools else []
                system = build_system_prompt(room=room, now=self._now(), has_tools=bool(specs))
                messages: list[Message] = [
                    {"role": "system", "content": system},
                    *session.history,
                    {"role": "user", "content": text},
                ]
                reply = await self._run(messages, specs, tools, room, timings, gone)
                timings.stage = "saving the answer"
                if gone():
                    # Nothing awaits between this and the saving: an answer
                    # is saved only while someone was still waiting for it.
                    raise CallerGone
                if deadline.expired():
                    # Something refused to stop when told to and answered
                    # late. The caller has been given up on, so this is not
                    # an answer anyone heard.
                    raise TimeoutError
                # Only what was said and what was answered is remembered. The
                # tool traffic in between is not needed to follow the
                # conversation.
                self._sessions.record(session, text, reply)
                facts["exchanges"] = len(session.history) // 2
                facts["reply_chars"] = len(reply)
        except TimeoutError as error:
            raise LLMUnavailable(
                f"the request took longer than {self._turn_timeout_seconds:g} seconds"
            ) from error
        return TurnResult(reply=reply, session_id=session.id, timings=timings)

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
        timings: Timings,
        gone: Callable[[], bool] = lambda: False,
    ) -> str:
        """Asks the LLM, runs the tools it wants, and repeats until it answers
        in words. Returns the reply, and fills in where the time went."""
        calls_made = 0
        # A server may connect while the LLM is thinking. Only what was
        # offered at the start of the turn may be called in it.
        allowed = {spec["function"]["name"] for spec in specs}
        while True:
            # Once the limit is reached the tools are withdrawn, so the next
            # answer has to be words. Each round with tools makes at least one
            # call, so this loop runs at most max_tool_calls + 1 times.
            offered = specs if calls_made < self._max_tool_calls else []
            if gone():
                # Whatever did not stop when told to: the LLM is not asked
                # again for someone who has left.
                raise CallerGone
            asked = self._read_clock()
            timings.stage = f"waiting for the LLM (call {timings.llm_calls + 1})"
            try:
                answer = await self._llm.complete(messages, offered or None)
            finally:
                # Counted even when the call fails or is cut off: a turn that
                # timed out is the one whose timings matter most.
                timings.llm += self._since(asked)
                timings.llm_calls += 1
            if not answer.tool_calls:
                reply = clean_reply(answer.content)
                if not reply:
                    raise LLMError(
                        "the LLM's answer had nothing to say once its reasoning was removed"
                    )
                return reply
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
                    called = self._read_clock()
                    timings.stage = f"in the tool {call.name[:80]}"
                    worked = False
                    try:
                        result = await tools.call(call.name, call.arguments, room=room)
                        # The tools say whether it worked. Text alone cannot:
                        # a tool may rightly return words that begin "Error:".
                        worked = getattr(result, "ok", not result.startswith("Error:"))
                    finally:
                        timings.tools.append(
                            ToolTiming(
                                name=call.name[:80], seconds=self._since(called), ok=bool(worked)
                            )
                        )
                messages.append({"role": "tool", "tool_call_id": call.id, "content": result})


def _never_raising(check: Callable[[], bool] | None) -> Callable[[], bool]:
    """The caller's own account of whether it has gone, as something that
    cannot fail: why a turn ended must not change how."""

    def gone() -> bool:
        try:
            return bool(check is not None and check())
        except Exception:  # noqa: BLE001
            return False

    return gone


def _log_turn(outcome: str, timings: Timings, facts: dict[str, Any]) -> None:
    """One line per turn, whatever became of it: the word `turn`, then JSON.

    What was said and what was answered are not in it, only how long they
    were. Names that come from outside are cut short; JSON escapes the rest,
    so nothing in them can start a line of its own.
    """
    session = facts.get("session")
    room = facts.get("room")
    line = {
        "outcome": outcome,
        "session": session[:64] if isinstance(session, str) else None,
        "room": room[:40] if isinstance(room, str) else None,
        "total_ms": timings.total_ms,
        "wait_ms": timings.wait_ms,
        "llm_ms": timings.llm_ms,
        "llm_calls": timings.llm_calls,
        "tool_ms": timings.tool_ms,
        "tools": [{"name": tool.name, "ms": tool.ms, "ok": tool.ok} for tool in timings.tools],
        "text_chars": facts.get("text_chars"),
        "reply_chars": facts.get("reply_chars"),
        "exchanges": facts.get("exchanges"),
    }
    if outcome == "cancelled":
        # Who ended it, the caller or the service, and what it was doing.
        line["cancelled_by"] = facts.get("cancelled_by")
        line["stage"] = facts.get("stage")
    turn_log.info("turn %s", json.dumps(line, ensure_ascii=True))


def _log_given_up(timings: Timings, facts: dict[str, Any]) -> None:
    """A warning when the caller stopped waiting: how long it had been, what
    the turn was doing, and which tools had finished, since what they did
    stays done. Nothing that was said or answered."""
    session = facts.get("session")
    done = [tool.name for tool in timings.tools if tool.ok]
    log.warning(
        "the caller gave up after %d ms, %s: the turn was cancelled and nothing was saved"
        " to conversation %s; tools that had already run: %s",
        timings.total_ms,
        json.dumps(str(facts.get("stage"))[:120], ensure_ascii=True),
        json.dumps(session[:64] if isinstance(session, str) else None, ensure_ascii=True),
        json.dumps(done, ensure_ascii=True) if done else "none",
    )
