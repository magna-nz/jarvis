"""A caller that stops waiting cancels its turn (issue #79)."""

import asyncio
import json
import logging

import pytest
from fastapi.testclient import TestClient

from jarvis_orchestrator.sessions import SessionStore
from jarvis_orchestrator.turn import CallerGone, Orchestrator
from tests.fakes import FakeLLM, FakeTools


def build(llm, tools=None) -> tuple[Orchestrator, SessionStore]:
    sessions = SessionStore(idle_seconds=300, max_exchanges=10, max_count=100)
    return Orchestrator(llm, sessions, tools=tools), sessions


@pytest.fixture(autouse=True)
def capture(caplog):
    caplog.set_level(logging.INFO)


def turn_lines(caplog) -> list[dict]:
    return [
        json.loads(record.getMessage().partition(" ")[2])
        for record in caplog.records
        if record.name == "jarvis_orchestrator.turns"
    ]


def warnings(caplog) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "jarvis_orchestrator.turn" and record.levelno == logging.WARNING
    ]


async def cut_short(jarvis, text, *, gone=True, **options):
    left = []
    turn = asyncio.create_task(jarvis.converse(text, caller_gone=lambda: bool(left), **options))
    await asyncio.sleep(0.02)
    if gone:
        left.append(True)
    turn.cancel()
    (ended,) = await asyncio.gather(turn, return_exceptions=True)
    assert isinstance(ended, asyncio.CancelledError)


async def test_nothing_is_saved_and_the_llm_is_not_asked_again(caplog):
    llm = FakeLLM("heard", "never heard", "third")
    jarvis, _ = build(llm)
    await jarvis.converse("one", session_id="s")
    llm.gate = asyncio.Event()
    await cut_short(jarvis, "SECRET two", session_id="s", room="Kitchen")
    llm.gate = None
    assert len(llm.calls) == 2
    await jarvis.converse("three", session_id="s")
    # The conversation is as it was after what was last heard.
    assert [m["content"] for m in llm.calls[2][1:]] == ["one", "heard", "three"]

    line = turn_lines(caplog)[1]
    assert line["outcome"] == "cancelled" and line["cancelled_by"] == "caller"
    assert line["stage"] == "waiting for the LLM (call 1)"
    (warning,) = warnings(caplog)
    assert "the caller gave up after" in warning and "waiting for the LLM (call 1)" in warning
    assert '"s"' in warning and "tools that had already run: none" in warning
    # Not what was said.
    assert "SECRET" not in warning and "SECRET" not in json.dumps(line)


async def test_a_tool_that_had_run_is_named_and_the_one_cut_off_is_not(caplog):
    class SlowSecond(FakeTools):
        async def call(self, name, arguments, *, room):
            if name == "demo__slow":
                await asyncio.sleep(10)
            return await super().call(name, arguments, room=room)

    llm = FakeLLM([("demo__quick", "{}"), ("demo__slow", "{}")], "done")
    jarvis, _ = build(llm, SlowSecond(demo__quick="ok", demo__slow="ok"))
    await cut_short(jarvis, "go")
    (line,) = turn_lines(caplog)
    assert line["stage"] == "in the tool demo__slow"
    assert [(tool["name"], tool["ok"]) for tool in line["tools"]] == [
        ("demo__quick", True),
        ("demo__slow", False),
    ]
    (warning,) = warnings(caplog)
    assert 'tools that had already run: ["demo__quick"]' in warning


async def test_given_up_on_while_waiting_for_the_conversation(caplog):
    llm = FakeLLM("first")
    llm.gate = asyncio.Event()
    jarvis, _ = build(llm)
    first = asyncio.create_task(jarvis.converse("one", session_id="s"))
    await asyncio.sleep(0.02)
    await cut_short(jarvis, "two", session_id="s")
    (line,) = turn_lines(caplog)
    assert line["stage"] == "waiting for the conversation" and line["llm_calls"] == 0
    llm.gate.set()
    await first


async def test_a_turn_the_service_cancels_is_not_blamed_on_the_caller(caplog):
    llm = FakeLLM("never")
    llm.gate = asyncio.Event()
    jarvis, _ = build(llm)
    await cut_short(jarvis, "one", gone=False)
    turn = asyncio.create_task(jarvis.converse("two"))
    await asyncio.sleep(0.02)
    turn.cancel()
    await asyncio.gather(turn, return_exceptions=True)
    assert [line["cancelled_by"] for line in turn_lines(caplog)] == ["service", "service"]
    assert warnings(caplog) == []


async def test_a_caller_check_that_fails_changes_nothing(caplog):
    llm = FakeLLM("never")
    llm.gate = asyncio.Event()
    jarvis, _ = build(llm)

    def broken() -> bool:
        raise RuntimeError("no")

    turn = asyncio.create_task(jarvis.converse("one", caller_gone=broken))
    await asyncio.sleep(0.02)
    turn.cancel()
    (ended,) = await asyncio.gather(turn, return_exceptions=True)
    assert isinstance(ended, asyncio.CancelledError)
    assert turn_lines(caplog)[0]["cancelled_by"] == "service"


async def test_a_tool_that_will_not_stop_does_not_get_the_llm_asked_again(caplog):
    """Something that swallows its cancellation and answers anyway: the
    turn looks for itself before it goes on."""
    left = []

    class Deaf(FakeTools):
        async def call(self, name, arguments, *, room):
            left.append(True)  # the caller leaves while the tool runs
            return await super().call(name, arguments, room=room)

    llm = FakeLLM([("demo__quick", "{}")], "never heard")
    jarvis, sessions = build(llm, Deaf(demo__quick="ok"))
    with pytest.raises(CallerGone):
        await jarvis.converse("go", session_id="s", caller_gone=lambda: bool(left))
    assert len(llm.calls) == 1
    (line,) = turn_lines(caplog)
    assert line["outcome"] == "cancelled" and line["cancelled_by"] == "caller"
    (warning,) = warnings(caplog)
    assert 'tools that had already run: ["demo__quick"]' in warning
    # The conversation is free again, and empty.
    llm.replies.append("fresh")
    await jarvis.converse("again", session_id="s")
    assert [m["content"] for m in llm.calls[-1][1:]] == ["again"]


async def test_an_answer_that_comes_after_the_caller_left_is_not_saved(caplog):
    left = []

    class LeavesDuring(FakeLLM):
        async def complete(self, messages, tools=None):
            reply = await super().complete(messages, tools)
            left.append(True)
            return reply

    llm = LeavesDuring("never heard", "fresh")
    jarvis, _ = build(llm)
    with pytest.raises(CallerGone):
        await jarvis.converse("one", session_id="s", caller_gone=lambda: len(left) == 1)
    assert turn_lines(caplog)[0]["stage"] == "saving the answer"
    await jarvis.converse("two", session_id="s")
    assert [m["content"] for m in llm.calls[-1][1:]] == ["two"]


async def test_the_warning_is_given_though_the_turn_line_cannot_be_written(caplog, monkeypatch):
    import jarvis_orchestrator.turn as turn_module

    def broken(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(turn_module.turn_log, "info", broken)
    llm = FakeLLM("never")
    llm.gate = asyncio.Event()
    jarvis, _ = build(llm)
    await cut_short(jarvis, "one")
    assert len(warnings(caplog)) == 1


async def test_a_turn_that_ends_normally_says_nothing_of_cancelling(caplog):
    jarvis, _ = build(FakeLLM("fine"))
    await jarvis.converse("one", caller_gone=lambda: False)
    (line,) = turn_lines(caplog)
    assert line["outcome"] == "ok" and "cancelled_by" not in line and "stage" not in line
    assert warnings(caplog) == []


def test_a_caller_that_waits_is_answered_as_before():
    from jarvis_orchestrator.app import create_app
    from jarvis_orchestrator.config import Settings

    settings = Settings(_env_file=None, tools_config="")
    with TestClient(create_app(settings, llm=FakeLLM("hello"))) as client:
        response = client.post("/v1/converse", json={"text": "hi"})
    assert response.status_code == 200 and response.json()["reply"] == "hello"


class Connection:
    """One request to the app as uvicorn would make it, with the moment the
    caller leaves in the test's hands."""

    def __init__(self, app, body: dict) -> None:
        self.app, self.body = app, json.dumps(body).encode()
        self.leave = asyncio.Event()
        self.sent: list[dict] = []
        self._read = False

    async def receive(self) -> dict:
        if not self._read:
            self._read = True
            return {"type": "http.request", "body": self.body, "more_body": False}
        await self.leave.wait()
        return {"type": "http.disconnect"}

    async def send(self, message: dict) -> None:
        self.sent.append(message)

    def start(self) -> asyncio.Task:
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
            "path": "/v1/converse", "raw_path": b"/v1/converse", "query_string": b"",
            "headers": [(b"content-type", b"application/json")], "scheme": "http",
            "server": ("test", 80), "client": ("test", 1), "root_path": "",
        }  # fmt: skip
        return asyncio.create_task(self.app(scope, self.receive, self.send))

    @property
    def status(self) -> int | None:
        return next((m["status"] for m in self.sent if m["type"] == "http.response.start"), None)


@pytest.fixture
async def service():
    from jarvis_orchestrator.app import create_app
    from jarvis_orchestrator.config import Settings

    llm = FakeLLM()
    app = create_app(Settings(_env_file=None, tools_config="", session_max_count=1), llm=llm)
    async with app.router.lifespan_context(app):
        yield app, llm


def others() -> set:
    return {task for task in asyncio.all_tasks() if task is not asyncio.current_task()}


async def test_through_the_service_the_caller_leaving_ends_the_turn_and_leaves_no_task(
    service, caplog
):
    app, llm = service
    before = others()
    llm.replies[:] = ["never heard", "fresh"]
    llm.gate = asyncio.Event()
    connection = Connection(app, {"text": "one", "session_id": "s"})
    request = connection.start()
    await asyncio.sleep(0.02)
    connection.leave.set()
    await asyncio.wait_for(request, 2)
    assert connection.status == 499
    assert others() == before
    assert turn_lines(caplog)[0]["cancelled_by"] == "caller" and len(warnings(caplog)) == 1
    # The conversation is free at once, and has nothing in it.
    llm.gate = None
    again = Connection(app, {"text": "two", "session_id": "s"})
    await asyncio.wait_for(again.start(), 2)
    assert again.status == 200
    assert [m["content"] for m in llm.calls[-1][1:]] == ["two"]


async def test_a_request_the_service_cancels_takes_its_turn_with_it(service, caplog):
    app, llm = service
    before = others()
    llm.gate = asyncio.Event()
    connection = Connection(app, {"text": "one", "session_id": "s"})
    request = connection.start()
    await asyncio.sleep(0.02)
    request.cancel()
    await asyncio.gather(request, return_exceptions=True)
    assert others() == before
    assert turn_lines(caplog)[0]["cancelled_by"] == "service" and warnings(caplog) == []


async def test_a_turn_something_else_cancels_is_not_answered_as_a_caller_leaving(
    service, monkeypatch
):
    """The turn is stopped from outside, and the caller leaves before the
    request sees it: the cancellation is passed on, not made a 499."""
    app, llm = service
    llm.gate = asyncio.Event()
    turns = []
    real = asyncio.Task

    def remembering(coro, **options):
        task = real(coro, **options)
        turns.append(task)
        return task

    monkeypatch.setattr(asyncio, "Task", remembering)
    connection = Connection(app, {"text": "one"})
    request = connection.start()
    await asyncio.sleep(0.02)
    turns[-1].cancel()
    connection.leave.set()
    (ended,) = await asyncio.gather(request, return_exceptions=True)
    assert isinstance(ended, asyncio.CancelledError) and connection.status is None


async def test_a_request_cancelled_while_it_tidies_up_is_still_cancelled():
    from jarvis_orchestrator.app import _ended

    release = asyncio.Event()

    async def slow_to_stop():
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            await release.wait()
            raise

    task = asyncio.create_task(slow_to_stop())
    await asyncio.sleep(0)
    task.cancel()
    waiting = asyncio.create_task(_ended(task))
    await asyncio.sleep(0.01)
    waiting.cancel()
    await asyncio.sleep(0.01)
    assert not waiting.done()  # it still sees the task to its end
    release.set()
    (ended,) = await asyncio.gather(waiting, return_exceptions=True)
    assert isinstance(ended, asyncio.CancelledError) and task.done()


async def test_a_connection_that_cannot_be_watched_is_a_caller_still_waiting(service):
    app, llm = service
    llm.replies[:] = ["hello"]
    connection = Connection(app, {"text": "one"})
    read = connection.receive

    async def receive() -> dict:
        if connection._read:
            raise RuntimeError("cannot watch")
        return await read()

    connection.receive = receive
    await asyncio.wait_for(connection.start(), 2)
    assert connection.status == 200


async def test_turns_take_their_places_in_the_order_the_requests_came(service):
    """With room for one conversation, the second request is told the
    service is busy, as it was when a turn was not a task of its own."""
    app, llm = service
    llm.gate = asyncio.Event()
    first = Connection(app, {"text": "one", "session_id": "a"})
    second = Connection(app, {"text": "two", "session_id": "b"})
    started = [first.start(), second.start()]
    await asyncio.sleep(0.02)
    llm.gate.set()
    await asyncio.wait_for(asyncio.gather(*started), 2)
    assert (first.status, second.status) == (200, 503)
