"""Tool calling end to end, with nothing faked inside the orchestrator.

The orchestrator runs under uvicorn, reads a real tools.toml, and connects as
an MCP client to a real tool server: once started as a child process over
stdio, once reached over HTTP. A stand-in LLM server plays the model.
"""

import json
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from jarvis_orchestrator.app import create_app
from jarvis_orchestrator.config import Settings
from jarvis_orchestrator.tools import ToolConfigError
from tests.fake_tool_server import SECRET_NUMBER
from tests.fakes import FakeLLMServer, free_port, serve

TOOL_SERVER = Path(__file__).parent.parent / "fake_tool_server.py"
PROJECT = TOOL_SERVER.parent.parent


def toml_string(value: str) -> str:
    return json.dumps(value)  # a JSON string is a valid TOML basic string


def stdio_config(name: str = "demo") -> str:
    return (
        f"[servers.{name}]\n"
        f"command = {toml_string(sys.executable)}\n"
        f"args = [{toml_string(str(TOOL_SERVER))}]\n"
        f"cwd = {toml_string(str(PROJECT))}\n"
    )


def wait_for_port(port: int, process: subprocess.Popen) -> None:
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError("the fake tool server exited")
        try:
            httpx.get(f"http://127.0.0.1:{port}/", timeout=0.5)
            return
        except httpx.HTTPError:
            time.sleep(0.1)
    raise RuntimeError("the fake tool server did not start")


def start_http_tool_server(port: int) -> subprocess.Popen:
    process = subprocess.Popen(
        [sys.executable, str(TOOL_SERVER), "--http", str(port)],
        cwd=PROJECT,
        env={**os.environ, "PYTHONPATH": str(PROJECT)},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        wait_for_port(port, process)
    except BaseException:
        stop(process)
        raise
    return process


def stop(process: subprocess.Popen) -> None:
    process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=10)


@pytest.fixture
def llm() -> Iterator[tuple[FakeLLMServer, str]]:
    fake = FakeLLMServer()
    with serve(fake.app) as url:
        yield fake, url


def running(tmp_path: Path, llm_url: str, config: str, **settings) -> Iterator[httpx.Client]:
    path = tmp_path / "tools.toml"
    path.write_text(config)
    options = {
        "llm_base_url": f"{llm_url}/v1",
        "llm_model": "fake-model",
        "tools_config": str(path),
        "tool_retry_seconds": 0.2,
    } | settings
    with (
        serve(create_app(Settings(_env_file=None, **options))) as url,
        httpx.Client(base_url=url, timeout=30) as http,
    ):
        yield http


def tool_results(request: dict) -> list[str]:
    return [m["content"] for m in request["messages"] if m["role"] == "tool"]


def offered_names(request: dict) -> list[str]:
    return [tool["function"]["name"] for tool in request.get("tools", [])]


@pytest.fixture(params=["stdio", "http"])
def transport(request, tmp_path) -> Iterator[str]:
    """The tools.toml text for one way of reaching the fake tool server."""
    if request.param == "stdio":
        yield stdio_config()
        return
    port = free_port()
    process = start_http_tool_server(port)
    try:
        yield f'[servers.demo]\nurl = "http://127.0.0.1:{port}/mcp"\n'
    finally:
        stop(process)


def test_a_tool_is_offered_called_and_its_result_used(tmp_path, llm, transport):
    fake, url = llm
    for jarvis in running(tmp_path, url, transport):
        assert jarvis.get("/healthz").json()["tool_servers"] == {"demo": "connected"}

        fake.script = [
            {"tool_calls": [("demo__secret_number", "{}")]},
            {"content": f"The secret number is {SECRET_NUMBER}."},
        ]
        response = jarvis.post("/v1/converse", json={"text": "what is the secret number?"})

        assert response.status_code == 200
        assert response.json()["reply"] == f"The secret number is {SECRET_NUMBER}."
        first, second = fake.requests
        assert "demo__secret_number" in offered_names(first)
        assert "You have tools" in first["messages"][0]["content"]
        assert tool_results(second) == [f"The secret number is {SECRET_NUMBER}."]
        assert second["messages"][-2]["tool_calls"][0]["function"]["name"] == "demo__secret_number"


def test_the_room_is_filled_in_from_the_request(tmp_path, llm, transport):
    fake, url = llm
    for jarvis in running(tmp_path, url, transport):
        fake.script = [
            {"tool_calls": [("demo__set_lamp", '{"state": "on", "room": "garage"}')]},
            {"content": "The lamp is on."},
            {"tool_calls": [("demo__lamp_state", "{}")]},
            {"content": "It is on."},
        ]
        jarvis.post("/v1/converse", json={"text": "lamp on", "room": "kitchen", "session_id": "s"})
        jarvis.post(
            "/v1/converse", json={"text": "is it on?", "room": "kitchen", "session_id": "s"}
        )

        lamp = next(
            t for t in fake.requests[0]["tools"] if t["function"]["name"] == "demo__set_lamp"
        )
        assert list(lamp["function"]["parameters"]["properties"]) == ["state"]
        assert tool_results(fake.requests[1]) == ["The kitchen lamp is now on."]
        # The tool server kept its state between turns: one lasting connection.
        assert tool_results(fake.requests[3]) == ["The kitchen lamp is on."]
        # And the second turn's history has the words only, not the tool traffic.
        assert [m["role"] for m in fake.requests[2]["messages"]] == [
            "system", "user", "assistant", "user",
        ]  # fmt: skip


def test_a_failing_tool_is_explained_not_fatal(tmp_path, llm, transport):
    fake, url = llm
    for jarvis in running(tmp_path, url, transport):
        fake.script = [
            {"tool_calls": [("demo__open_garage", "{}")]},
            {"content": "Sorry, the garage door is jammed."},
        ]
        response = jarvis.post("/v1/converse", json={"text": "open the garage"})
        assert response.json()["reply"] == "Sorry, the garage door is jammed."
        (result,) = tool_results(fake.requests[1])
        assert result.startswith("Error:") and "jammed" in result


def test_a_slow_tool_is_given_up_on(tmp_path, llm):
    fake, url = llm
    for jarvis in running(tmp_path, url, stdio_config(), tool_timeout_seconds=0.5):
        fake.script = [
            {"tool_calls": [("demo__water_garden", "{}")]},
            {"content": "That took too long."},
            {"tool_calls": [("demo__add", '{"a": 2, "b": 2}')]},
            {"content": "Four."},
        ]
        started = time.monotonic()
        assert jarvis.post("/v1/converse", json={"text": "water"}).json()["reply"] == (
            "That took too long."
        )
        assert time.monotonic() - started < 5
        assert tool_results(fake.requests[1]) == [
            "Error: the tool did not answer within 0.5 seconds"
        ]
        # The connection is still good afterwards.
        jarvis.post("/v1/converse", json={"text": "two plus two"})
        assert tool_results(fake.requests[3]) == ["4"]


def test_tool_calls_are_limited_per_request(tmp_path, llm):
    fake, url = llm
    for jarvis in running(tmp_path, url, stdio_config(), max_tool_calls_per_turn=2):
        fake.script = [{"tool_calls": [("demo__add", '{"a": 1, "b": 1}')]}] * 2 + [
            {"content": "I stopped there."}
        ]
        response = jarvis.post("/v1/converse", json={"text": "keep adding"})
        assert response.json()["reply"] == "I stopped there."
        assert ["tools" in request for request in fake.requests] == [True, True, False]


def test_a_tool_server_that_is_not_there_does_not_stop_the_orchestrator(tmp_path, llm):
    fake, url = llm
    config = stdio_config() + '\n[servers.gone]\ncommand = "/nonexistent/tool-server"\n'
    config += f'\n[servers.nowhere]\nurl = "http://127.0.0.1:{free_port()}/mcp"\n'
    for jarvis in running(tmp_path, url, config, tool_connect_timeout_seconds=3):
        assert jarvis.get("/healthz").json()["tool_servers"] == {
            "demo": "connected",
            "gone": "unavailable",
            "nowhere": "unavailable",
        }
        fake.script = [{"tool_calls": [("demo__add", '{"a": 1, "b": 2}')]}, {"content": "Three."}]
        assert jarvis.post("/v1/converse", json={"text": "add"}).json()["reply"] == "Three."
        assert all(name.startswith("demo__") for name in offered_names(fake.requests[0]))


def test_with_every_tool_server_down_it_still_answers_questions(tmp_path, llm):
    fake, url = llm
    config = '[servers.gone]\ncommand = "/nonexistent/tool-server"\n'
    for jarvis in running(tmp_path, url, config):
        response = jarvis.post("/v1/converse", json={"text": "hello"})
        assert response.status_code == 200
        assert "tools" not in fake.requests[0]
        assert "You have tools" not in fake.requests[0]["messages"][0]["content"]


def test_a_tool_server_that_dies_is_reconnected(tmp_path, llm):
    fake, url = llm
    for jarvis in running(tmp_path, url, stdio_config()):
        fake.script = [
            {"tool_calls": [("demo__crash", "{}")]},
            {"content": "Something went wrong."},
        ]
        response = jarvis.post("/v1/converse", json={"text": "crash it"})
        assert response.json()["reply"] == "Something went wrong."
        assert tool_results(fake.requests[1]) == [
            "Error: the demo tools are not available right now"
        ]

        deadline = time.monotonic() + 15
        while jarvis.get("/healthz").json()["tool_servers"] != {"demo": "connected"}:
            assert time.monotonic() < deadline, "the tool server was not reconnected"
            time.sleep(0.1)
        fake.script = [{"tool_calls": [("demo__add", '{"a": 2, "b": 3}')]}, {"content": "Five."}]
        assert jarvis.post("/v1/converse", json={"text": "add"}).json()["reply"] == "Five."
        assert tool_results(fake.requests[-1]) == ["5"]


def test_an_http_tool_server_that_starts_late_is_picked_up(tmp_path, llm):
    fake, url = llm
    port = free_port()
    config = f'[servers.demo]\nurl = "http://127.0.0.1:{port}/mcp"\n'
    for jarvis in running(tmp_path, url, config, tool_connect_timeout_seconds=3):
        assert jarvis.get("/healthz").json()["tool_servers"] == {"demo": "unavailable"}
        process = start_http_tool_server(port)
        try:
            deadline = time.monotonic() + 15
            while jarvis.get("/healthz").json()["tool_servers"] != {"demo": "connected"}:
                assert time.monotonic() < deadline, "the tool server was not picked up"
                time.sleep(0.1)
            fake.script = [
                {"tool_calls": [("demo__add", '{"a": 4, "b": 4}')]},
                {"content": "Eight."},
            ]
            assert jarvis.post("/v1/converse", json={"text": "add"}).json()["reply"] == "Eight."
        finally:
            stop(process)


def test_no_tools_file_means_no_tools(tmp_path, llm, monkeypatch):
    fake, url = llm
    monkeypatch.chdir(tmp_path)
    settings = Settings(_env_file=None, llm_base_url=f"{url}/v1", llm_model="fake-model")
    with serve(create_app(settings)) as base, httpx.Client(base_url=base, timeout=10) as jarvis:
        assert jarvis.get("/healthz").json()["tool_servers"] == {}
        assert jarvis.post("/v1/converse", json={"text": "hi"}).status_code == 200
        assert "tools" not in fake.requests[0]


def test_a_tools_file_in_the_working_directory_is_found(tmp_path, llm, monkeypatch):
    fake, url = llm
    (tmp_path / "tools.toml").write_text(stdio_config())
    monkeypatch.chdir(tmp_path)
    settings = Settings(_env_file=None, llm_base_url=f"{url}/v1", llm_model="fake-model")
    with serve(create_app(settings)) as base, httpx.Client(base_url=base, timeout=10) as jarvis:
        assert jarvis.get("/healthz").json()["tool_servers"] == {"demo": "connected"}


def test_a_named_tools_file_that_is_missing_or_wrong_stops_startup(tmp_path):
    with pytest.raises(ToolConfigError, match="cannot be read"):
        create_app(Settings(_env_file=None, tools_config=str(tmp_path / "nope.toml")))
    bad = tmp_path / "tools.toml"
    bad.write_text("[servers.demo]\n")
    with pytest.raises(ToolConfigError, match="exactly one of"):
        create_app(Settings(_env_file=None, tools_config=str(bad)))
