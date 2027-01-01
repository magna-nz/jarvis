"""The tool side on its own: configuration, naming, the room, calls, failures."""

import asyncio
from pathlib import Path

import pytest

from jarvis_orchestrator.tools import (
    ServerConfig,
    Toolbox,
    ToolConfigError,
    ToolServer,
    describe_tool,
    load_server_configs,
)
from tests.fake_tool_server import SECRET_NUMBER, build_server


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "tools.toml"
    path.write_text(text)
    return path


# --- the configuration file


def test_a_file_lists_servers_of_both_kinds(tmp_path):
    configs = load_server_configs(
        write(
            tmp_path,
            """
            [servers.home-assistant]
            url = "http://localhost:8123/api/mcp"
            token_env = "HA_TOKEN"

            [servers.demo]
            command = "python"
            args = ["server.py", "--quiet"]
            env = { MODE = "test" }
            """,
        )
    )
    assert list(configs) == ["home-assistant", "demo"]
    assert configs["home-assistant"].transport == "http"
    assert configs["home-assistant"].token_env == "HA_TOKEN"
    assert configs["demo"].transport == "stdio"
    assert configs["demo"].args == ["server.py", "--quiet"]
    assert configs["demo"].env == {"MODE": "test"}


def test_an_empty_file_means_no_servers(tmp_path):
    assert load_server_configs(write(tmp_path, "")) == {}


@pytest.mark.parametrize(
    ("text", "complaint"),
    [
        ("[servers.demo]\n", "exactly one of 'command' or 'url'"),
        ('[servers.demo]\ncommand = "x"\nurl = "http://h/mcp"\n', "exactly one of"),
        ('[servers.demo]\nurl = "localhost:1/mcp"\n', "must start with http"),
        ('[servers.demo]\nurl = "http://h/mcp"\nargs = ["a"]\n', "only go with 'command'"),
        ('[servers.demo]\ncommand = "x"\ntoken_env = "T"\n', "only go with 'url'"),
        ('[servers.demo]\ncommand = "x"\ntoken = "secret"\n', "token"),
        ('[servers.Demo]\ncommand = "x"\n', "server name 'Demo'"),
        ('[servers."a b"]\ncommand = "x"\n', "server name"),
        ('[server.demo]\ncommand = "x"\n', "unknown section 'server'"),
        ('servers = "demo"\n', "must be a table"),
        ("[servers.demo\n", "not valid TOML"),
    ],
)
def test_a_wrong_file_is_refused_with_a_reason(tmp_path, text, complaint):
    with pytest.raises(ToolConfigError, match=complaint) as caught:
        load_server_configs(write(tmp_path, text))
    assert "tools.toml" in str(caught.value)
    assert "secret" not in str(caught.value)


def test_a_missing_file_is_refused(tmp_path):
    with pytest.raises(ToolConfigError, match="cannot be read"):
        load_server_configs(tmp_path / "nope.toml")


# --- how a tool is described to the LLM


LAMP_SCHEMA = {
    "type": "object",
    "properties": {"state": {"type": "string"}, "room": {"type": "string"}},
    "required": ["state", "room"],
}


def test_a_tool_is_named_after_its_server():
    tool = describe_tool("demo", "set_lamp", "Turn  the lamp\non.", LAMP_SCHEMA)
    assert tool.name == "demo__set_lamp"
    assert tool.spec() == {
        "type": "function",
        "function": {
            "name": "demo__set_lamp",
            "description": "Turn the lamp on.",
            "parameters": {
                "type": "object",
                "properties": {"state": {"type": "string"}},
                "required": ["state"],
            },
        },
    }


def test_the_room_is_hidden_from_the_llm_and_the_servers_schema_is_untouched():
    tool = describe_tool("demo", "set_lamp", "", LAMP_SCHEMA)
    assert tool.takes_room and tool.room_required
    assert "room" not in tool.parameters["properties"]
    assert "room" in LAMP_SCHEMA["properties"] and LAMP_SCHEMA["required"] == ["state", "room"]


def test_a_tool_without_a_room_is_left_alone():
    tool = describe_tool("demo", "add", "", {"type": "object", "properties": {"a": {}}})
    assert not tool.takes_room and not tool.room_required


def test_an_optional_room_is_still_hidden():
    schema = {"type": "object", "properties": {"room": {"type": "string"}}}
    tool = describe_tool("demo", "lamp_state", "", schema)
    assert tool.takes_room and not tool.room_required
    assert tool.parameters == {"type": "object", "properties": {}}


@pytest.mark.parametrize("schema", [None, {}, "nope", {"type": "string"}, {"type": "object"}])
def test_a_missing_or_odd_schema_becomes_no_arguments(schema):
    tool = describe_tool("demo", "ping", None, schema)
    assert tool.parameters == {"type": "object", "properties": {}}
    assert tool.description == ""


def test_odd_characters_in_a_tool_name_are_replaced():
    assert describe_tool("demo", "lights.turn on", "", {}).name == "demo__lights_turn_on"


def test_a_name_too_long_for_the_api_cannot_be_offered():
    assert describe_tool("demo", "x" * 60, "", {}) is None


# --- a toolbox connected to a real tool server, in-process


def toolbox_for(*servers: ToolServer, max_result_chars: int = 4000) -> Toolbox:
    return Toolbox(servers=list(servers), max_result_chars=max_result_chars)


def in_process(name: str = "demo", **options) -> ToolServer:
    settings = {"call_timeout_seconds": 5, "connect_timeout_seconds": 5, "retry_seconds": 0.05}
    return ToolServer(name, None, target=build_server(name), **(settings | options))


@pytest.fixture
async def toolbox():
    box = toolbox_for(in_process())
    await box.start(wait_seconds=5)
    yield box
    await box.aclose()


async def test_the_servers_tools_are_listed(toolbox):
    names = [spec["function"]["name"] for spec in toolbox.specs()]
    assert "demo__set_lamp" in names and "demo__secret_number" in names
    assert toolbox.status() == {"demo": "connected"}
    lamp = next(s for s in toolbox.specs() if s["function"]["name"] == "demo__set_lamp")
    assert list(lamp["function"]["parameters"]["properties"]) == ["state"]


async def test_a_call_returns_the_tools_text(toolbox):
    assert await toolbox.call("demo__add", '{"a": 2, "b": 3}', room=None) == "5"
    assert str(SECRET_NUMBER) in await toolbox.call("demo__secret_number", "", room=None)


async def test_the_room_comes_from_the_request(toolbox):
    result = await toolbox.call("demo__set_lamp", '{"state": "on"}', room="kitchen")
    assert result == "The kitchen lamp is now on."


async def test_a_room_from_the_llm_is_ignored(toolbox):
    result = await toolbox.call(
        "demo__set_lamp", '{"state": "on", "room": "garage"}', room="kitchen"
    )
    assert result == "The kitchen lamp is now on."
    # And a tool that takes no room never receives one the LLM made up.
    assert await toolbox.call("demo__add", '{"a": 1, "b": 1, "room": "garage"}', room=None) == "2"


async def test_a_tool_that_needs_a_room_fails_clearly_without_one(toolbox):
    result = await toolbox.call("demo__set_lamp", '{"state": "on", "room": "garage"}', room=None)
    assert result.startswith("Error: this needs a room")


async def test_an_optional_room_is_simply_left_out(toolbox):
    assert (
        await toolbox.call("demo__lamp_state", "{}", room=None) == "The unknown room lamp is off."
    )


@pytest.mark.parametrize(
    ("name", "arguments", "expected"),
    [
        ("demo__nope", "{}", "Error: there is no tool called 'demo__nope'."),
        ("nope", "{}", "Error: there is no tool called 'nope'."),
        ("demo__add", "{not json", "Error: the arguments were not valid JSON."),
        ("demo__add", "[1, 2]", "Error: the arguments must be a JSON object."),
        ("demo__add", '"x"', "Error: the arguments must be a JSON object."),
        (
            "demo__open_garage",
            "{}",
            "Error: Error executing tool open_garage: the garage door is jammed",
        ),
    ],
)
async def test_what_goes_wrong_comes_back_as_an_error_for_the_llm(
    toolbox, name, arguments, expected
):
    assert await toolbox.call(name, arguments, room="kitchen") == expected


async def test_wrong_arguments_are_the_tools_error_and_the_connection_survives(toolbox):
    result = await toolbox.call("demo__add", '{"a": "one"}', room=None)
    assert result.startswith("Error:")
    assert await toolbox.call("demo__add", '{"a": 1, "b": 1}', room=None) == "2"


async def test_a_slow_tool_is_given_up_on_and_the_connection_survives():
    box = toolbox_for(in_process(call_timeout_seconds=0.2))
    await box.start(wait_seconds=5)
    try:
        started = asyncio.get_running_loop().time()
        result = await box.call("demo__water_garden", "{}", room=None)
        assert result == "Error: the tool did not answer within 0.2 seconds"
        assert asyncio.get_running_loop().time() - started < 2
        assert await box.call("demo__add", '{"a": 1, "b": 1}', room=None) == "2"
    finally:
        await box.aclose()


async def test_a_long_result_is_cut_short():
    box = toolbox_for(in_process(), max_result_chars=200)
    await box.start(wait_seconds=5)
    try:
        assert len(await box.call("demo__read_manual", "{}", room=None)) == 200
    finally:
        await box.aclose()


async def test_two_servers_keep_their_tools_apart():
    box = toolbox_for(in_process("upstairs"), in_process("downstairs"))
    await box.start(wait_seconds=5)
    try:
        names = [spec["function"]["name"] for spec in box.specs()]
        assert "upstairs__set_lamp" in names and "downstairs__set_lamp" in names
        await box.call("upstairs__set_lamp", '{"state": "on"}', room="hall")
        assert await box.call("upstairs__lamp_state", "{}", room="hall") == "The hall lamp is on."
        assert (
            await box.call("downstairs__lamp_state", "{}", room="hall") == "The hall lamp is off."
        )
    finally:
        await box.aclose()


# --- servers that are down


def unreachable(name: str = "gone", **options) -> ToolServer:
    settings = {"call_timeout_seconds": 5, "connect_timeout_seconds": 2, "retry_seconds": 0.05}
    config = ServerConfig(command="/nonexistent/tool-server")
    return ToolServer(name, config, **(settings | options))


async def test_a_server_that_cannot_start_costs_only_its_own_tools():
    box = toolbox_for(unreachable(), in_process())
    started = asyncio.get_running_loop().time()
    await box.start(wait_seconds=5)
    try:
        assert asyncio.get_running_loop().time() - started < 4
        assert box.status() == {"gone": "unavailable", "demo": "connected"}
        assert all(s["function"]["name"].startswith("demo__") for s in box.specs())
        assert await box.call("demo__add", '{"a": 1, "b": 1}', room=None) == "2"
        assert (await box.call("gone__anything", "{}", room=None)).startswith("Error: there is no")
    finally:
        await box.aclose()


async def test_starting_does_not_wait_forever_for_a_server_that_hangs():
    class Hangs:
        async def __aenter__(self):
            await asyncio.sleep(60)

        async def __aexit__(self, *error):
            return None

    server = ToolServer(
        "stuck", None, target=Hangs(),
        call_timeout_seconds=5, connect_timeout_seconds=30, retry_seconds=30,
    )  # fmt: skip
    box = toolbox_for(server)
    started = asyncio.get_running_loop().time()
    await box.start(wait_seconds=0.2)
    try:
        assert asyncio.get_running_loop().time() - started < 2
        assert box.status() == {"stuck": "unavailable"} and box.specs() == []
    finally:
        await box.aclose()


async def test_a_server_that_comes_up_later_is_picked_up():
    server = unreachable("late", retry_seconds=0.05)
    box = toolbox_for(server)
    await box.start(wait_seconds=5)
    try:
        assert box.specs() == []
        server._target = build_server("late")  # the server "starts"
        for _ in range(100):
            if box.specs():
                break
            await asyncio.sleep(0.05)
        assert await box.call("late__add", '{"a": 2, "b": 2}', room=None) == "4"
    finally:
        await box.aclose()


async def test_a_missing_token_makes_the_server_unavailable_not_the_orchestrator(monkeypatch):
    monkeypatch.delenv("JARVIS_TEST_TOKEN", raising=False)
    config = ServerConfig(url="http://127.0.0.1:9/mcp", token_env="JARVIS_TEST_TOKEN")
    server = ToolServer(
        "locked", config, call_timeout_seconds=5, connect_timeout_seconds=2, retry_seconds=30
    )
    box = toolbox_for(server)
    await box.start(wait_seconds=5)
    try:
        assert box.status() == {"locked": "unavailable"}
        assert "is not set" in server.last_error
    finally:
        await box.aclose()


async def test_closing_is_safe_twice_and_before_starting():
    box = toolbox_for(in_process())
    await box.aclose()
    await box.start(wait_seconds=5)
    await box.aclose()
    await box.aclose()
    assert box.specs() == []


def test_our_own_tool_server_is_run_from_beside_the_orchestrator(tmp_path, monkeypatch):
    import sys

    from jarvis_orchestrator.tools import _beside_us

    bin_ = tmp_path / "bin"
    bin_.mkdir()
    for name in ("python", "jarvis-tool-reminders", "uv", "jarvis-tool-unreadable"):
        (bin_ / name).write_text("#!/bin/sh\n")
        (bin_ / name).chmod(0o755)
    (bin_ / "jarvis-tool-unreadable").chmod(0o644)
    monkeypatch.setattr(sys, "executable", str(bin_ / "python"))
    assert _beside_us("jarvis-tool-reminders") == str(bin_ / "jarvis-tool-reminders")
    # Every other command is exactly what the file says, as it always was:
    # a server that names "python" gets the one on its own PATH, not ours.
    for command in [
        "python",
        "uv",
        "jarvis-tool-missing",
        "jarvis-tool-unreadable",
        "./jarvis-tool-reminders",
        "/usr/bin/jarvis-tool-reminders",
        "jarvis-tool-../python",
    ]:
        assert _beside_us(command) == command


def test_a_server_started_as_a_process_is_told_what_the_orchestrator_gives_it():
    from jarvis_orchestrator.tools import ServerConfig, ToolServer

    def env_of(config_env: dict[str, str]) -> dict[str, str]:
        server = ToolServer(
            "demo",
            ServerConfig(command="demo", env=config_env),
            call_timeout_seconds=1,
            connect_timeout_seconds=1,
            retry_seconds=1,
            own_env={"JARVIS_URL": "http://127.0.0.1:9000"},
        )
        return server._stdio_parameters().env

    assert env_of({})["JARVIS_URL"] == "http://127.0.0.1:9000"
    # Its own section of the file has the last word.
    assert env_of({"JARVIS_URL": "http://elsewhere:1"})["JARVIS_URL"] == "http://elsewhere:1"
