"""A tool server that is a real program, started and stopped at awkward moments.

These use a child process that never speaks MCP, so the connection is stuck
half-open: the case where stopping has to be done carefully or the child is
left running.
"""

import asyncio
import http.server
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from jarvis_orchestrator.app import create_app
from jarvis_orchestrator.config import Settings
from jarvis_orchestrator.tools import ServerConfig, Toolbox, ToolServer
from tests.fakes import FakeLLM

MARK = "jarvis-test-silent-child"
SILENT = ["-c", f"import time; time.sleep(600)  # {MARK}"]
ROOT = Path(__file__).resolve().parents[2]
FAKE_SERVER = str(ROOT / "tests" / "fake_tool_server.py")


def children() -> list[str]:
    listing = subprocess.run(
        ["ps", "-axo", "pid=,command="], capture_output=True, text=True, check=True
    )
    return [line.split()[0] for line in listing.stdout.splitlines() if MARK in line]


@pytest.fixture(autouse=True)
def no_children_left():
    assert children() == []
    yield
    left = children()
    for pid in left:
        subprocess.run(["kill", "-9", pid], check=False)
    assert left == []


def silent_server(**options) -> ToolServer:
    settings = {"call_timeout_seconds": 5, "connect_timeout_seconds": 1, "retry_seconds": 30}
    return ToolServer(
        "hang", ServerConfig(command=sys.executable, args=SILENT), **(settings | options)
    )


@pytest.mark.parametrize("close_after", [0.3, 1.2, 2.0, 4.0])
async def test_a_server_stuck_connecting_is_stopped_cleanly_whenever_we_stop(close_after):
    """Before, during and after the connect timeout's own tidying up."""
    before = len(asyncio.all_tasks())
    server = silent_server()
    server.start()
    await asyncio.sleep(close_after)
    started = asyncio.get_running_loop().time()
    await server.aclose()
    assert asyncio.get_running_loop().time() - started < 6
    await asyncio.sleep(0.1)
    assert children() == []
    assert len(asyncio.all_tasks()) == before


@pytest.mark.parametrize("cancel_after", [0.3, 1.5])
async def test_a_cancelled_start_leaves_no_process(cancel_after):
    before = len(asyncio.all_tasks())
    box = Toolbox(servers=[silent_server(connect_timeout_seconds=2)])
    starting = asyncio.create_task(box.start(wait_seconds=30))
    await asyncio.sleep(cancel_after)
    starting.cancel()
    await asyncio.gather(starting, return_exceptions=True)
    await asyncio.sleep(0.1)
    assert children() == []
    assert len(asyncio.all_tasks()) == before


async def test_a_server_that_hangs_while_connecting_is_given_up_on_and_tried_again():
    server = silent_server(connect_timeout_seconds=0.5, retry_seconds=0.2)
    server.start()
    try:
        await asyncio.wait_for(server.first_attempt(), 5)
        assert not server.connected and server.last_error
        first = children()
        for _ in range(100):
            if children() not in ([], first):
                break
            await asyncio.sleep(0.05)
        assert children() not in ([], first)  # a fresh process: it tried again
    finally:
        await server.aclose()


def write_config(tmp_path, text):
    path = tmp_path / "tools.toml"
    path.write_text(text)
    return str(path)


def test_the_service_stops_its_tool_servers_when_it_stops(tmp_path, monkeypatch):
    run_fake = f"import runpy; runpy.run_path({FAKE_SERVER!r}, run_name='__main__')  # {MARK}"
    marked = ["-c", run_fake]
    config = write_config(
        tmp_path,
        f"[servers.demo]\ncommand = {sys.executable!r}\nargs = {marked!r}\n"
        f"[servers.hang]\ncommand = {sys.executable!r}\nargs = {SILENT!r}\n",
    )
    # Long enough for a Python process to start on a busy machine.
    settings = Settings(tools_config=config, tool_connect_timeout_seconds=5)
    with TestClient(create_app(settings, llm=FakeLLM("hi"))) as client:
        status = client.get("/healthz").json()["tool_servers"]
        assert status == {"demo": "connected", "hang": "unavailable"}
        assert len(children()) == 2
    assert children() == []


def test_the_token_is_sent_to_an_http_tool_server(tmp_path, monkeypatch):
    seen: list[str | None] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append(self.headers.get("Authorization"))
            self.send_response(500)
            self.end_headers()

        def log_message(self, *args):
            pass

    httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("DEMO_TOKEN", "tok123")
        config = write_config(
            tmp_path,
            f'[servers.demo]\nurl = "http://127.0.0.1:{httpd.server_port}/mcp"\n'
            'token_env = "DEMO_TOKEN"\n',
        )
        with TestClient(create_app(Settings(tools_config=config), llm=FakeLLM("hi"))):
            pass
    finally:
        httpd.shutdown()
        thread.join()
        httpd.server_close()
    assert seen and set(seen) == {"Bearer tok123"}


def test_a_token_from_a_file_is_sent_and_a_replaced_one_is_picked_up(tmp_path):
    seen: list[str | None] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append(self.headers.get("Authorization"))
            self.send_response(500)
            self.end_headers()

        def log_message(self, *args):
            pass

    httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    token = tmp_path / "ha-token"
    try:
        config = write_config(
            tmp_path,
            f'[servers.demo]\nurl = "http://127.0.0.1:{httpd.server_port}/mcp"\n'
            f'token_file = "{token}"\n',
        )
        settings = Settings(tools_config=config, tool_retry_seconds=0.1)
        # Not there yet: the orchestrator still starts, with that server down.
        with TestClient(create_app(settings, llm=FakeLLM("hi"))) as client:
            assert client.get("/healthz").json()["tool_servers"] == {"demo": "unavailable"}
            assert seen == []
            token.write_text("first\n")
            deadline = time.monotonic() + 10
            while "Bearer first" not in seen and time.monotonic() < deadline:
                time.sleep(0.05)
            token.write_text("second\n")
            while "Bearer second" not in seen and time.monotonic() < deadline:
                time.sleep(0.05)
    finally:
        httpd.shutdown()
        thread.join()
        httpd.server_close()
    assert "Bearer first" in seen and "Bearer second" in seen


def test_a_token_replaced_while_connected_makes_a_new_connection(tmp_path, caplog):
    """A connection keeps the token it was made with, so a replaced token
    has to end it: the old one may have been revoked."""
    from tests.fakes import free_port
    from tests.integration.test_http_tools import start_http_tool_server, stop

    port = free_port()
    process = start_http_tool_server(port)
    token = tmp_path / "ha-token"
    token.write_text("first\n")
    try:
        config = write_config(
            tmp_path,
            f'[servers.demo]\nurl = "http://127.0.0.1:{port}/mcp"\ntoken_file = "{token}"\n',
        )
        settings = Settings(tools_config=config, tool_retry_seconds=0.2)
        with caplog.at_level("INFO"), TestClient(create_app(settings, llm=FakeLLM("hi"))) as client:
            assert client.get("/healthz").json()["tool_servers"] == {"demo": "connected"}

            def connections() -> int:
                return sum("demo connected" in r.getMessage() for r in caplog.records)

            time.sleep(1)
            assert connections() == 1, "an unchanged token must not cost the connection"
            token.write_text("second\n")
            deadline = time.monotonic() + 10
            while connections() < 2 and time.monotonic() < deadline:
                time.sleep(0.05)
            assert connections() == 2
            assert any("token changed" in r.getMessage() for r in caplog.records)
            assert client.get("/healthz").json()["tool_servers"] == {"demo": "connected"}
    finally:
        stop(process)
    assert not any("first" in r.getMessage() or "second" in r.getMessage() for r in caplog.records)
