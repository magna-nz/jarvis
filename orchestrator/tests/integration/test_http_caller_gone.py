"""Over real HTTP: a caller that stops waiting cancels its turn (issue #79)."""

import json
import logging
import time

import httpx
import pytest

from jarvis_orchestrator.app import create_app
from jarvis_orchestrator.config import Settings
from tests.fakes import FakeLLMServer, serve


@pytest.fixture
def stack():
    fake = FakeLLMServer()
    with serve(fake.app) as llm_url:
        settings = Settings(
            _env_file=None, llm_base_url=f"{llm_url}/v1", llm_model="fake-model", tools_config=""
        )
        with serve(create_app(settings)) as url:
            yield fake, url


def wait_for(condition, seconds=5.0):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "it did not happen in time"
        time.sleep(0.02)


def test_a_caller_that_times_out_leaves_the_conversation_as_it_was(stack, caplog):
    caplog.set_level(logging.INFO)
    fake, url = stack
    heard = httpx.post(f"{url}/v1/converse", json={"text": "one", "session_id": "s"}).json()
    assert heard["reply"] == "Answer 1 to: one"

    fake.behaviour, fake.delay = "slow", 1.5
    started = time.monotonic()
    with pytest.raises(httpx.ReadTimeout):
        httpx.post(f"{url}/v1/converse", json={"text": "two", "session_id": "s"}, timeout=0.3)

    def cancelled_lines():
        return [
            json.loads(record.getMessage().partition(" ")[2])
            for record in caplog.records
            if record.name == "jarvis_orchestrator.turns" and '"cancelled"' in record.getMessage()
        ]

    wait_for(cancelled_lines)
    # Cancelled when the caller left, not when the LLM at last answered.
    assert time.monotonic() - started < 1.2
    (line,) = cancelled_lines()
    assert line["cancelled_by"] == "caller" and line["session"] == "s"
    assert line["stage"] == "waiting for the LLM (call 1)"
    assert any(
        record.levelno == logging.WARNING and "the caller gave up after" in record.getMessage()
        for record in caplog.records
    )

    # Once the slow answer would have come, the conversation still has only
    # what was heard.
    time.sleep(1.5)
    fake.behaviour = "ok"
    again = httpx.post(f"{url}/v1/converse", json={"text": "three", "session_id": "s"}).json()
    assert [m["content"] for m in fake.requests[-1]["messages"][1:]] == [
        "one",
        "Answer 1 to: one",
        "three",
    ]
    assert again["reply"] == "Answer 2 to: three"


def test_a_caller_that_waits_is_answered(stack):
    fake, url = stack
    fake.behaviour, fake.delay = "slow", 0.4
    answer = httpx.post(f"{url}/v1/converse", json={"text": "one"}, timeout=5)
    assert answer.status_code == 200 and answer.json()["reply"] == "Answer 1 to: one"


def test_no_more_is_asked_of_the_llm_and_the_conversation_is_free_at_once(stack):
    """The turn would have gone on to a second call to the LLM."""
    fake, url = stack
    fake.behaviour, fake.delay = "slow", 1.0
    with pytest.raises(httpx.ReadTimeout):
        httpx.post(f"{url}/v1/converse", json={"text": "one", "session_id": "s"}, timeout=0.3)
    fake.behaviour = "ok"
    started = time.monotonic()
    again = httpx.post(f"{url}/v1/converse", json={"text": "two", "session_id": "s"}, timeout=5)
    # Not after the slow answer: the conversation was let go when the caller left.
    assert time.monotonic() - started < 0.5 and again.json()["reply"] == "Answer 1 to: two"
    time.sleep(1.2)
    assert len(fake.requests) == 2
