"""Where a turn's time went: the numbers, and the one log line (SPEC.md, 7)."""

import asyncio
import json
import logging
from datetime import datetime

import pytest

from jarvis_orchestrator.llm import LLMError, LLMUnavailable
from jarvis_orchestrator.sessions import SessionsFull, SessionStore
from jarvis_orchestrator.turn import Orchestrator
from tests.fakes import FakeLLM, FakeTools

NOW = datetime(2027, 1, 4, 7, 5)


class Clock:
    """A clock the test moves by hand, in seconds."""

    def __init__(self) -> None:
        self.time = 100.0

    def __call__(self) -> float:
        return self.time


class TimedLLM(FakeLLM):
    """Each answer takes the next of the given times."""

    def __init__(self, clock: Clock, seconds: list[float], *replies) -> None:
        super().__init__(*replies)
        self.clock, self.seconds = clock, list(seconds)

    async def complete(self, messages, tools=None):
        self.clock.time += self.seconds.pop(0)
        return await super().complete(messages, tools)


class TimedTools(FakeTools):
    def __init__(self, clock: Clock, seconds: dict[str, float], **results) -> None:
        super().__init__(**results)
        self.clock, self.seconds = clock, seconds

    async def call(self, name, arguments, *, room):
        self.clock.time += self.seconds[name]
        return await super().call(name, arguments, room=room)


def build(llm, clock, tools=None, **options) -> tuple[Orchestrator, SessionStore]:
    sessions = SessionStore(idle_seconds=300, max_exchanges=10, max_count=options.pop("max", 100))
    jarvis = Orchestrator(llm, sessions, tools=tools, now=lambda: NOW, clock=clock, **options)
    return jarvis, sessions


def turn_lines(caplog) -> list[dict]:
    lines = []
    for record in caplog.records:
        if record.name == "jarvis_orchestrator.turns":
            word, _, rest = record.getMessage().partition(" ")
            assert word == "turn"
            lines.append(json.loads(rest))
    return lines


@pytest.fixture(autouse=True)
def capture(caplog):
    caplog.set_level(logging.INFO, logger="jarvis_orchestrator.turns")


async def test_a_plain_answer_reports_the_llms_time_and_the_total(caplog):
    clock = Clock()
    jarvis, _ = build(TimedLLM(clock, [0.8], "Paris."), clock)
    result = await jarvis.converse("capital of France?", room="kitchen")
    timings = result.timings
    assert (timings.total_ms, timings.llm_ms, timings.llm_calls) == (800, 800, 1)
    assert timings.tools == [] and timings.tool_ms == 0 and timings.wait_ms == 0

    (line,) = turn_lines(caplog)
    assert line == {
        "outcome": "ok",
        "session": result.session_id,
        "room": "kitchen",
        "total_ms": 800,
        "wait_ms": 0,
        "llm_ms": 800,
        "llm_calls": 1,
        "tool_ms": 0,
        "tools": [],
        "text_chars": len("capital of France?"),
        "reply_chars": len("Paris."),
        "exchanges": 1,
    }


async def test_each_tool_call_is_timed_on_its_own(caplog):
    clock = Clock()
    llm = TimedLLM(
        clock,
        [0.5, 0.25, 0.3],
        [("demo__lamp_state", "{}"), ("demo__open_garage", "{}")],
        [("demo__lamp_state", "{}")],
        "The lamp is off and the garage is jammed.",
    )
    tools = TimedTools(
        clock,
        {"demo__lamp_state": 0.04, "demo__open_garage": 1.5},
        demo__lamp_state="off",
        demo__open_garage="Error: the door is jammed",
    )
    jarvis, _ = build(llm, clock, tools)
    result = await jarvis.converse("lamp and garage?")

    (line,) = turn_lines(caplog)
    assert line["tools"] == [
        {"name": "demo__lamp_state", "ms": 40, "ok": True},
        {"name": "demo__open_garage", "ms": 1500, "ok": False},
        {"name": "demo__lamp_state", "ms": 40, "ok": True},
    ]
    assert (line["llm_ms"], line["llm_calls"], line["tool_ms"]) == (1050, 3, 1580)
    assert line["total_ms"] == 2630 == result.timings.total_ms


async def test_waiting_for_an_earlier_turn_is_counted_apart_from_the_llm(caplog):
    clock = Clock()
    llm = FakeLLM("first", "second")
    llm.gate = asyncio.Event()
    jarvis, _ = build(llm, clock)
    first = asyncio.create_task(jarvis.converse("one", session_id="s"))
    await asyncio.sleep(0.01)
    second = asyncio.create_task(jarvis.converse("two", session_id="s"))
    await asyncio.sleep(0.01)
    clock.time += 2.0  # the first turn holds the session this long
    llm.gate.set()
    await asyncio.gather(first, second)

    waits = sorted(line["wait_ms"] for line in turn_lines(caplog))
    assert waits == [0, 2000]


async def test_the_words_themselves_are_never_in_the_log(caplog):
    clock = Clock()
    caplog.set_level(logging.DEBUG)
    llm = TimedLLM(clock, [0.1, 0.1], [("demo__note", '{"text": "hunter2"}')], "Saved it.")
    tools = TimedTools(clock, {"demo__note": 0.1}, demo__note="stored xyzzy")
    jarvis, _ = build(llm, clock, tools)
    await jarvis.converse("my password is swordfish")
    everything = "\n".join(record.getMessage() for record in caplog.records)
    for private in ("swordfish", "hunter2", "xyzzy", "Saved it"):
        assert private not in everything


async def test_names_from_outside_cannot_forge_a_log_line(caplog):
    clock = Clock()
    jarvis, _ = build(TimedLLM(clock, [0.1], "ok"), clock)
    nasty = 'kitchen"}\nturn {"outcome": "ok", "forged": true' + "x" * 200
    await jarvis.converse("hi", session_id="s\n" + "y" * 300, room=nasty)
    (record,) = [r for r in caplog.records if r.name == "jarvis_orchestrator.turns"]
    message = record.getMessage()
    assert "\n" not in message and "\r" not in message
    (line,) = turn_lines(caplog)
    assert "forged" not in line
    assert len(line["room"]) == 40 and len(line["session"]) == 64


@pytest.mark.parametrize(
    ("failure", "raised", "outcome"),
    [
        (LLMUnavailable("down"), LLMUnavailable, "llm_unavailable"),
        (LLMError("nonsense"), LLMError, "llm_failed"),
        (RuntimeError("a bug"), RuntimeError, "error"),
    ],
)
async def test_a_failed_turn_still_writes_its_line(caplog, failure, raised, outcome):
    clock = Clock()

    class Failing(FakeLLM):
        async def complete(self, messages, tools=None):
            clock.time += 0.7
            raise failure

    jarvis, _ = build(Failing(), clock)
    with pytest.raises(raised):
        await jarvis.converse("hello", room="office")
    (line,) = turn_lines(caplog)
    assert line["outcome"] == outcome
    assert (line["total_ms"], line["llm_ms"], line["llm_calls"]) == (700, 700, 1)
    assert line["reply_chars"] is None and line["room"] == "office"


async def test_a_turn_that_ran_out_of_time_shows_where_the_time_went(caplog):
    class Slow(FakeLLM):
        async def complete(self, messages, tools=None):
            if len(self.calls) == 1:
                await asyncio.sleep(10)
            return await super().complete(messages, tools)

    llm = Slow([("demo__add", "{}")], "never")
    sessions = SessionStore(idle_seconds=300, max_exchanges=10, max_count=100)
    jarvis = Orchestrator(
        llm, sessions, tools=FakeTools(demo__add="2"), now=lambda: NOW, turn_timeout_seconds=0.2
    )
    with pytest.raises(LLMUnavailable):
        await jarvis.converse("add")
    (line,) = turn_lines(caplog)
    assert line["outcome"] == "llm_unavailable"
    assert line["llm_calls"] == 2 and [t["name"] for t in line["tools"]] == ["demo__add"]
    assert 150 <= line["llm_ms"] <= line["total_ms"] < 2000


async def test_no_room_for_another_conversation_is_logged_as_busy(caplog):
    clock = Clock()
    llm = FakeLLM("first")
    llm.gate = asyncio.Event()
    jarvis, _ = build(llm, clock, max=1)
    first = asyncio.create_task(jarvis.converse("one", session_id="a"))
    await asyncio.sleep(0.01)
    with pytest.raises(SessionsFull):
        await jarvis.converse("two", session_id="b")
    assert [line["outcome"] for line in turn_lines(caplog)] == ["busy"]
    llm.gate.set()
    await first


async def test_a_cancelled_turn_is_logged_as_cancelled(caplog):
    clock = Clock()
    llm = FakeLLM("first")
    llm.gate = asyncio.Event()
    jarvis, _ = build(llm, clock)
    turn = asyncio.create_task(jarvis.converse("one"))
    await asyncio.sleep(0.01)
    turn.cancel()
    await asyncio.gather(turn, return_exceptions=True)
    assert [line["outcome"] for line in turn_lines(caplog)] == ["cancelled"]


async def test_a_clock_that_goes_backwards_never_gives_a_negative_time(caplog):
    clock = Clock()
    jarvis, _ = build(TimedLLM(clock, [-5.0], "ok"), clock)
    result = await jarvis.converse("hi")
    assert result.timings.total_ms == 0 and result.timings.llm_ms == 0
