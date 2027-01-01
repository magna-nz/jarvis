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
    second = asyncio.create_task(jarvis.converse("the second", session_id="s"))
    await asyncio.sleep(0.01)
    clock.time += 2.0  # the first turn holds the session this long
    llm.gate.set()
    await asyncio.gather(first, second)

    waits = {line["text_chars"]: line["wait_ms"] for line in turn_lines(caplog)}
    assert waits == {len("one"): 0, len("the second"): 2000}
    # Waiting is part of the total but is not the LLM's time.
    late = next(line for line in turn_lines(caplog) if line["wait_ms"])
    assert late["total_ms"] == 2000 and late["llm_ms"] == 0


async def test_the_words_themselves_are_never_in_the_log(caplog):
    clock = Clock()
    caplog.set_level(logging.DEBUG)
    llm = TimedLLM(clock, [0.1, 0.1], [("demo__note", '{"text": "hunter2"}')], "Saved it.")
    tools = TimedTools(clock, {"demo__note": 0.1}, demo__note="stored xyzzy")
    jarvis, _ = build(llm, clock, tools)
    await jarvis.converse("my password is swordfish")
    assert len(turn_lines(caplog)) == 1  # it did log; the words are just not there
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
    assert 50 <= line["llm_ms"] <= line["total_ms"]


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
    (line,) = turn_lines(caplog)
    assert line["outcome"] == "cancelled"
    assert line["llm_calls"] == 1  # the call that was cut off is counted


async def test_a_clock_that_goes_backwards_never_gives_a_negative_time(caplog):
    clock = Clock()
    jarvis, _ = build(TimedLLM(clock, [-5.0], "ok"), clock)
    result = await jarvis.converse("hi")
    assert result.timings.total_ms == 0 and result.timings.llm_ms == 0


# --- what the review found


async def test_a_turn_given_up_on_while_waiting_reports_the_wait(caplog):
    clock = Clock()
    llm = FakeLLM("first")
    llm.gate = asyncio.Event()
    jarvis, _ = build(llm, clock)
    first = asyncio.create_task(jarvis.converse("one", session_id="s"))
    await asyncio.sleep(0.01)
    second = asyncio.create_task(jarvis.converse("two", session_id="s"))
    await asyncio.sleep(0.01)
    clock.time += 2.0
    second.cancel()
    (ended,) = await asyncio.gather(second, return_exceptions=True)
    assert isinstance(ended, asyncio.CancelledError)
    (line,) = turn_lines(caplog)
    assert line["outcome"] == "cancelled"
    assert (line["total_ms"], line["wait_ms"], line["llm_calls"]) == (2000, 2000, 0)
    llm.gate.set()
    await first


async def test_a_turn_cancelled_inside_a_tool_still_counts_the_tool(caplog):
    clock = Clock()

    class Stuck(FakeTools):
        async def call(self, name, arguments, *, room):
            clock.time += 0.5
            await asyncio.sleep(10)

    llm = TimedLLM(clock, [0.2], [("demo__slow", "{}")])
    jarvis, _ = build(llm, clock, Stuck(demo__slow="x"))
    turn = asyncio.create_task(jarvis.converse("go"))
    await asyncio.sleep(0.05)
    turn.cancel()
    (ended,) = await asyncio.gather(turn, return_exceptions=True)
    assert isinstance(ended, asyncio.CancelledError)
    (line,) = turn_lines(caplog)
    assert line["outcome"] == "cancelled"
    assert line["tools"] == [{"name": "demo__slow", "ms": 500, "ok": False}]
    assert (line["llm_ms"], line["llm_calls"], line["total_ms"]) == (200, 1, 700)


async def test_many_short_stages_add_up_before_they_are_rounded(caplog):
    clock = Clock()
    llm = TimedLLM(
        clock,
        [0.0006] * 6,
        *[[("demo__quick", "{}")] for _ in range(5)],
        "done",
    )
    tools = TimedTools(clock, {"demo__quick": 0.00049}, demo__quick="ok")
    jarvis, _ = build(llm, clock, tools)
    await jarvis.converse("go")
    (line,) = turn_lines(caplog)
    assert line["llm_ms"] == 4  # 3.6 ms, not six times 1
    assert line["tool_ms"] == 2  # 2.45 ms, not five times 0
    assert line["total_ms"] == 6
    assert line["llm_ms"] + line["tool_ms"] <= line["total_ms"] + 1


async def test_a_tool_that_worked_counts_as_working_whatever_its_text_says(caplog):
    from mcp.server.mcpserver import MCPServer

    from jarvis_orchestrator.tools import Toolbox, ToolServer

    fake = MCPServer("demo", log_level="ERROR")

    @fake.tool()
    def printer_log() -> str:
        return "Error: no paper"

    @fake.tool()
    def broken() -> str:
        raise RuntimeError("it fell over")

    server = ToolServer(
        "demo", None, target=fake, call_timeout_seconds=5, connect_timeout_seconds=5,
        retry_seconds=30,
    )  # fmt: skip
    box = Toolbox(servers=[server])
    await box.start(wait_seconds=5)
    try:
        clock = Clock()
        llm = TimedLLM(
            clock, [0.1, 0.1], [("demo__printer_log", "{}"), ("demo__broken", "{}")], "ok"
        )
        jarvis, _ = build(llm, clock, box)
        await jarvis.converse("what does the printer say?")
    finally:
        await box.aclose()
    (line,) = turn_lines(caplog)
    assert [(t["name"], t["ok"]) for t in line["tools"]] == [
        ("demo__printer_log", True),
        ("demo__broken", False),
    ]


async def test_a_log_that_cannot_be_written_does_not_change_the_answer(caplog):
    class Broken(logging.Handler):
        def emit(self, record):
            raise OSError("disk full")

    handler = Broken()
    logger = logging.getLogger("jarvis_orchestrator.turns")
    logger.addHandler(handler)
    try:
        clock = Clock()
        jarvis, sessions = build(TimedLLM(clock, [0.1], "Paris."), clock)
        result = await jarvis.converse("capital?", session_id="s")
        assert result.reply == "Paris."

        class Down(FakeLLM):
            async def complete(self, messages, tools=None):
                raise LLMUnavailable("down")

        failing, _ = build(Down(), clock)
        with pytest.raises(LLMUnavailable):
            await failing.converse("hello")
    finally:
        logger.removeHandler(handler)


async def test_a_clock_that_breaks_does_not_change_the_answer():
    calls = 0

    def clock() -> float:
        nonlocal calls
        calls += 1
        if calls > 3:
            raise RuntimeError("no clock")
        return 1.0

    sessions = SessionStore(idle_seconds=300, max_exchanges=10, max_count=100)

    class Down(FakeLLM):
        async def complete(self, messages, tools=None):
            raise LLMError("nonsense")

    with pytest.raises(LLMError, match="nonsense"):
        await Orchestrator(Down(), sessions, now=lambda: NOW, clock=clock).converse("hi")


def test_a_turn_result_still_takes_its_fields_in_the_order_it_always_did():
    from jarvis_orchestrator.turn import TurnResult

    assert TurnResult("ok", "s", True).continue_listening is True


async def test_what_the_llm_server_says_when_it_refuses_is_not_logged(caplog):
    """An LLM server's error can quote the request back, words and all."""
    import httpx

    from jarvis_orchestrator.app import create_app
    from jarvis_orchestrator.config import Settings
    from jarvis_orchestrator.llm import OpenAICompatibleLLM

    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, text="bad prompt: my password is swordfish")

    caplog.set_level(logging.INFO)
    llm = OpenAICompatibleLLM(
        "http://llm.test/v1", "m", timeout_seconds=5, transport=httpx.MockTransport(refuse)
    )
    app = create_app(Settings(_env_file=None), llm=llm)
    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://t") as http,
    ):
        response = await http.post("/v1/converse", json={"text": "my password is swordfish"})
    assert response.status_code == 502
    assert "HTTP 400" in response.json()["message"]
    assert "swordfish" not in response.text
    assert "swordfish" not in "\n".join(r.getMessage() for r in caplog.records)
    assert turn_lines(caplog)[0]["outcome"] == "llm_failed"


# --- second review round


async def test_a_turn_that_ran_out_of_time_while_waiting_reports_the_wait(caplog):
    llm = FakeLLM("first")
    llm.gate = asyncio.Event()
    sessions = SessionStore(idle_seconds=300, max_exchanges=10, max_count=100)
    patient = Orchestrator(llm, sessions, now=lambda: NOW)
    hurried = Orchestrator(llm, sessions, now=lambda: NOW, turn_timeout_seconds=0.2)
    first = asyncio.create_task(patient.converse("one", session_id="s"))
    await asyncio.sleep(0.01)
    with pytest.raises(LLMUnavailable):
        await hurried.converse("the second", session_id="s")
    late = next(line for line in turn_lines(caplog) if line["text_chars"] == len("the second"))
    assert late["outcome"] == "llm_unavailable" and late["llm_calls"] == 0
    assert late["wait_ms"] == late["total_ms"] >= 150
    llm.gate.set()
    await asyncio.gather(first, return_exceptions=True)


async def test_a_clock_that_fails_once_does_not_invent_a_long_time(caplog):
    readings = iter([100.0, 100.0, RuntimeError("hiccup"), 100.1, 100.1, 100.1])

    def clock() -> float:
        reading = next(readings, 100.1)
        if isinstance(reading, Exception):
            raise reading
        return reading

    sessions = SessionStore(idle_seconds=300, max_exchanges=10, max_count=100)
    result = await Orchestrator(FakeLLM("ok"), sessions, now=lambda: NOW, clock=clock).converse(
        "hi"
    )
    assert result.timings.total_ms == 100 and result.timings.llm_ms <= 100


async def test_every_way_a_tool_call_can_fail_says_so_itself():
    """Not left to the text: the result carries whether it worked."""
    import copy

    from mcp.server.mcpserver import MCPServer

    from jarvis_orchestrator.tools import Toolbox, ToolResult, ToolServer

    fake = MCPServer("demo", log_level="ERROR")

    @fake.tool()
    def lamp(room: str) -> str:
        return f"{room} lamp on"

    @fake.tool()
    def broken() -> str:
        raise RuntimeError("it fell over")

    server = ToolServer(
        "demo", None, target=fake, call_timeout_seconds=5, connect_timeout_seconds=5,
        retry_seconds=30,
    )  # fmt: skip
    box = Toolbox(servers=[server])
    await box.start(wait_seconds=5)
    try:
        results = {
            "worked": await box.call("demo__lamp", "{}", room="kitchen"),
            "unknown": await box.call("demo__nope", "{}", room=None),
            "bad json": await box.call("demo__lamp", "{", room="kitchen"),
            "not an object": await box.call("demo__lamp", "[]", room="kitchen"),
            "no room": await box.call("demo__lamp", "{}", room=None),
            "raised": await box.call("demo__broken", "{}", room=None),
        }
    finally:
        await box.aclose()
    assert all(type(result) is ToolResult for result in results.values()), results
    assert {name: result.ok for name, result in results.items()} == {
        "worked": True,
        "unknown": False,
        "bad json": False,
        "not an object": False,
        "no room": False,
        "raised": False,
    }
    copied = copy.deepcopy(results["worked"])
    assert copied == "kitchen lamp on" and copied.ok is True


@pytest.fixture
def http_loggers():
    """The HTTP libraries' loggers, put back as they were afterwards."""
    loggers = [logging.getLogger(name) for name in ("httpx", "httpx2")]
    before = [logger.level for logger in loggers]
    for logger in loggers:
        logger.setLevel(logging.NOTSET)
    yield loggers
    for logger, level in zip(loggers, before, strict=True):
        logger.setLevel(level)


def test_in_daily_use_the_http_libraries_do_not_log_each_request(monkeypatch, http_loggers):
    import jarvis_orchestrator.__main__ as entry

    monkeypatch.setattr(entry.uvicorn, "run", lambda *args, **kwargs: None)
    entry.main()
    assert [logger.level for logger in http_loggers] == [logging.WARNING] * 2


def test_when_debugging_the_http_libraries_are_left_alone(monkeypatch, http_loggers):
    import jarvis_orchestrator.__main__ as entry

    monkeypatch.setattr(entry.uvicorn, "run", lambda *args, **kwargs: None)
    monkeypatch.setenv("LOG_LEVEL", "debug")
    entry.main()
    assert [logger.level for logger in http_loggers] == [logging.NOTSET] * 2


# --- what the verifier found


async def test_a_broken_llm_server_cannot_get_the_request_into_the_log(caplog):
    """A server that answers with nonsense can have that nonsense quoted in
    the error, and the nonsense may be the request itself."""
    import httpx

    from jarvis_orchestrator.app import create_app
    from jarvis_orchestrator.config import Settings
    from jarvis_orchestrator.llm import OpenAICompatibleLLM

    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.RemoteProtocolError("illegal status line: b'my password is swordfish'")

    caplog.set_level(logging.INFO)
    llm = OpenAICompatibleLLM(
        "http://llm.test/v1", "m", timeout_seconds=5, transport=httpx.MockTransport(broken)
    )
    app = create_app(Settings(_env_file=None), llm=llm)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as http,
    ):
        response = await http.post("/v1/converse", json={"text": "my password is swordfish"})
    assert response.status_code == 503
    assert response.json()["message"] == "the LLM could not be reached (RemoteProtocolError)"
    assert "swordfish" not in "\n".join(r.getMessage() for r in caplog.records)


async def test_a_tool_connection_that_breaks_does_not_log_what_the_tool_was_sent(caplog):
    from jarvis_orchestrator.tools import Tool, ToolServer, _Connection

    class Breaks:
        async def call_tool(self, name, arguments):
            raise ValueError(f"1 validation error: input_value='RESULT {arguments}'")

    caplog.set_level(logging.INFO)
    server = ToolServer(
        "demo", None, target=object(), call_timeout_seconds=5, connect_timeout_seconds=5,
        retry_seconds=30,
    )  # fmt: skip
    tool = Tool("demo__note", "demo", "note", "", {"type": "object"}, False, False)
    server._connection = _Connection(Breaks(), {tool.name: tool})
    worked, text = await server.call(tool, {"text": "hunter2"})
    assert not worked and "hunter2" not in text
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "failed during a call (ValueError)" in logged and "hunter2" not in logged
