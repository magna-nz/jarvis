"""A caller that stops waiting cancels its turn (issue #79)."""

import asyncio
import json
import logging

import pytest
from fastapi.testclient import TestClient

from jarvis_orchestrator.sessions import SessionStore
from jarvis_orchestrator.turn import Orchestrator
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
    turn = asyncio.create_task(jarvis.converse(text, caller_gone=lambda: gone, **options))
    await asyncio.sleep(0.02)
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
