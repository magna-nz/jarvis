"""Timings over real HTTP: in the answer, in the log, and through `jarvis ask`."""

import io
import json
import logging
import re
import sys

import pytest

from jarvis_orchestrator import cli
from jarvis_orchestrator.app import create_app
from jarvis_orchestrator.config import Settings
from tests.fakes import FakeLLMServer, free_port, serve

FAKE_SERVER = "tests/fake_tool_server.py"


@pytest.fixture
def stack(tmp_path):
    """The real service with a stand-in LLM and a real MCP tool server."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    config = tmp_path / "tools.toml"
    config.write_text(
        f"[servers.demo]\ncommand = {sys.executable!r}\nargs = [{str(root / FAKE_SERVER)!r}]\n"
    )
    fake = FakeLLMServer()
    with serve(fake.app) as llm_url:
        settings = Settings(
            _env_file=None,
            llm_base_url=f"{llm_url}/v1",
            llm_model="fake-model",
            tools_config=str(config),
            tool_timeout_seconds=1,
        )
        with serve(create_app(settings)) as url:
            yield fake, url


def turn_lines(caplog) -> list[dict]:
    return [
        json.loads(record.getMessage().partition(" ")[2])
        for record in caplog.records
        if record.name == "jarvis_orchestrator.turns"
    ]


def ask(url: str, *argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    status = cli.main(["ask", "--url", url, *argv], stdout=out, stderr=err)
    return status, out.getvalue(), err.getvalue()


def test_jarvis_ask_reaches_the_service_and_the_turn_is_logged(stack, caplog):
    caplog.set_level(logging.INFO, logger="jarvis_orchestrator.turns")
    fake, url = stack
    fake.behaviour, fake.delay = "slow", 0.3
    status, out, err = ask(url, "--room", "kitchen", "--json", "hello there")
    assert status == 0 and err == ""
    answer = json.loads(out)
    assert answer["reply"] == "Answer 1 to: hello there"
    timings = answer["timings"]
    assert 300 <= timings["llm_ms"] <= timings["total_ms"]
    assert timings["tool_ms"] == 0

    (line,) = turn_lines(caplog)
    assert line["outcome"] == "ok" and line["room"] == "kitchen"
    assert line["session"] == answer["session_id"]
    assert (line["total_ms"], line["llm_ms"]) == (timings["total_ms"], timings["llm_ms"])
    assert line["llm_calls"] == 1 and line["tools"] == []


def test_a_tool_call_shows_in_the_timings_and_in_what_ask_prints(stack, caplog):
    caplog.set_level(logging.INFO, logger="jarvis_orchestrator.turns")
    fake, url = stack
    fake.script = [
        {"tool_calls": [("demo__water_garden", "{}")]},
        {"content": "The garden did not answer."},
    ]
    status, out, err = ask(url, "--room", "kitchen", "--json", "water the garden")
    assert status == 0 and err == ""
    answer = json.loads(out)
    assert answer["reply"] == "The garden did not answer."

    # The tool sleeps for longer than the one second it is given, so its
    # time is known to be about a second whatever the machine.
    (line,) = turn_lines(caplog)
    (tool,) = line["tools"]
    assert tool["name"] == "demo__water_garden" and tool["ok"] is False
    assert 900 <= tool["ms"] == line["tool_ms"] <= line["total_ms"]
    assert line["llm_calls"] == 2
    # What came back with the reply is what was logged.
    assert answer["timings"] == {
        "total_ms": line["total_ms"],
        "llm_ms": line["llm_ms"],
        "tool_ms": line["tool_ms"],
    }


def test_ask_prints_tool_time_apart_from_the_llms(stack):
    fake, url = stack
    fake.script = [
        {"tool_calls": [("demo__water_garden", "{}")]},
        {"content": "The garden did not answer."},
    ]
    status, out, err = ask(url, "water the garden")
    assert status == 0 and out == "The garden did not answer.\n"
    assert re.search(r"LLM \d+\.\d\d s, tools \d+\.\d\d s\)", err)


def test_a_conversation_through_ask_keeps_its_session(stack):
    fake, url = stack
    out, err = io.StringIO(), io.StringIO()
    status = cli.main(
        ["ask", "--url", url, "--quiet"], stdin=["first\n", "second\n"], stdout=out, stderr=err
    )
    assert status == 0 and out.getvalue() == "Answer 1 to: first\nAnswer 2 to: second\n"
    assert [m["content"] for m in fake.requests[1]["messages"][1:]] == [
        "first",
        "Answer 1 to: first",
        "second",
    ]


def test_a_failed_turn_is_logged_and_ask_says_why(stack, caplog):
    caplog.set_level(logging.INFO, logger="jarvis_orchestrator.turns")
    fake, url = stack
    fake.behaviour = "error"
    status, out, err = ask(url, "hello")
    assert status == 1 and out == ""
    assert err.startswith("jarvis: ") and "HTTP 502" in err
    (line,) = turn_lines(caplog)
    assert line["outcome"] == "llm_failed" and line["llm_calls"] == 1


def test_ask_against_nothing_says_the_orchestrator_is_not_running():
    status, out, err = ask(f"http://127.0.0.1:{free_port()}", "--timeout", "3", "hello")
    assert status == 1 and out == ""
    assert "cannot reach the orchestrator" in err
