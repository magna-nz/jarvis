"""The names tools are offered to the LLM under.

A tool call can be lost without a word between the model and the server in
front of it when the tool's name is an awkward one. Measured with qwen3:8b on
Ollama: a hyphen in the name loses every call, and a second pair of
underscores loses five in six. So every name offered is the server, one pair
of underscores, the tool, in letters, digits and single underscores.
"""

import re

import pytest

from jarvis_orchestrator.tools import ToolConfigError, describe_tool, load_server_configs

SCHEMA = {"type": "object", "properties": {}}
OFFERED = re.compile(r"[A-Za-z0-9]+(_[A-Za-z0-9]+)*__[A-Za-z0-9]+(_[A-Za-z0-9]+)*")


def test_a_hyphen_in_the_servers_name_is_not_offered_to_the_llm():
    tool = describe_tool("home-assistant", "HassTurnOff", "", SCHEMA)
    assert tool.name == "home_assistant__HassTurnOff"
    # The server is still known by its own name, and the tool by its own.
    assert tool.server == "home-assistant" and tool.remote_name == "HassTurnOff"


def test_nor_is_one_in_the_tools_own_name():
    tool = describe_tool("demo", "set-lamp.now", "", SCHEMA)
    assert tool.name == "demo__set_lamp_now" and tool.remote_name == "set-lamp.now"


def test_a_pair_of_underscores_in_the_tools_own_name_becomes_one():
    """Home Assistant names its tools like this."""
    tool = describe_tool("home-assistant", "intent__HassTurnOff", "", SCHEMA)
    assert tool.name == "home_assistant__intent_HassTurnOff"
    assert tool.remote_name == "intent__HassTurnOff"


@pytest.mark.parametrize(
    ("server", "remote"),
    [
        ("home-assistant", "a-b"),
        ("a-b-c", "intent__Hass-Turn.On"),
        ("x", "_-_y__"),
        ("demo", "set_lamp"),
        ("demo", "a___b"),
    ],
)
def test_every_name_offered_has_exactly_one_pair_of_underscores(server, remote):
    name = describe_tool(server, remote, "", SCHEMA).name
    assert OFFERED.fullmatch(name) and name.count("__") == 1 and len(name) <= 64


@pytest.mark.parametrize("remote", ["", "-", "___", "x" * 64])
def test_a_tool_that_cannot_be_named_is_not_offered(remote):
    assert describe_tool("demo", remote, "", SCHEMA) is None


def test_two_servers_can_never_offer_the_same_name():
    offered = {
        describe_tool(server, remote, "", SCHEMA).name
        for server, remote in [("a-b", "c"), ("a", "b_c"), ("a", "bc"), ("ab", "c"), ("a-b-c", "d")]
    }
    assert len(offered) == 5


async def test_two_tools_that_come_to_the_same_name_are_both_offered():
    from mcp.server.mcpserver import MCPServer

    from jarvis_orchestrator.tools import Toolbox, ToolServer

    server = MCPServer("twins", log_level="ERROR")
    for name in ("lamp__on", "lamp_on", "lamp-on"):
        server.add_tool(lambda name=name: f"this is {name}", name=name, description=name)
    box = Toolbox(
        servers=[
            ToolServer("twins", None, target=server, call_timeout_seconds=5,
                       connect_timeout_seconds=5, retry_seconds=30)
        ],
        max_result_chars=4000,
    )  # fmt: skip
    await box.start(wait_seconds=5)
    try:
        offered = box.snapshot()
        names = sorted(spec["function"]["name"] for spec in offered.specs())
        # Each name reaches a different one of the three.
        reached = {str(await offered.call(name, "{}", room=None)) for name in names}
    finally:
        await box.aclose()
    assert names == ["twins__lamp_on", "twins__lamp_on_2", "twins__lamp_on_3"]
    assert reached == {"this is lamp__on", "this is lamp_on", "this is lamp-on"}


def test_a_server_name_cannot_end_in_a_line_break(tmp_path):
    """TOML allows it in a quoted key, and it would come to the same offered
    name as the server without one."""
    path = tmp_path / "tools.toml"
    path.write_text('[servers.ha]\ncommand = "x"\n[servers."ha\\n"]\ncommand = "x"\n')
    with pytest.raises(ToolConfigError):
        load_server_configs(path)


@pytest.mark.parametrize("name", ["a-", "a--b", "-a", "a_b", "A", "a" * 32, "a-b-"])
def test_a_server_name_that_could_blur_that_is_refused(tmp_path, name):
    path = tmp_path / "tools.toml"
    path.write_text(f'[servers."{name}"]\ncommand = "x"\n')
    with pytest.raises(ToolConfigError, match="server name"):
        load_server_configs(path)


@pytest.mark.parametrize("name", ["a", "home-assistant", "a1-b2-c3", "a" * 31])
def test_ordinary_server_names_are_accepted(tmp_path, name):
    path = tmp_path / "tools.toml"
    path.write_text(f'[servers."{name}"]\ncommand = "x"\n')
    assert list(load_server_configs(path)) == [name]


# --- offering only some of a server's tools


def _server(only, **options):
    from jarvis_orchestrator.tools import ServerConfig, ToolServer
    from tests.fake_tool_server import build_server

    config = ServerConfig(url="http://unused.invalid/mcp", only=only)
    return ToolServer(
        "demo", config, target=build_server("demo"), call_timeout_seconds=5,
        connect_timeout_seconds=5, **{"retry_seconds": 30, **options},
    )  # fmt: skip


async def _offered(only, caplog=None):
    from jarvis_orchestrator.tools import Toolbox

    server = _server(only)
    box = Toolbox(servers=[server], max_result_chars=4000)
    await box.start(wait_seconds=5)
    try:
        return sorted(spec["function"]["name"] for spec in box.snapshot().specs())
    finally:
        await box.aclose()


async def test_a_server_offers_all_its_tools_unless_told_otherwise():
    assert len(await _offered(None)) > 2


async def test_only_the_tools_named_are_offered():
    assert await _offered(["set_lamp", "lamp_state"]) == ["demo__lamp_state", "demo__set_lamp"]


async def test_a_name_the_server_does_not_have_is_said_once_and_costs_nothing(caplog):
    assert await _offered(["set_lamp", "set_lmap"]) == ["demo__set_lamp"]
    warnings = [r.getMessage() for r in caplog.records if "does not have" in r.getMessage()]
    assert len(warnings) == 1 and "set_lmap" in warnings[0]


async def test_it_is_still_said_once_when_the_server_is_asked_again(caplog):
    import asyncio

    from jarvis_orchestrator.tools import Toolbox

    box = Toolbox(
        servers=[_server(["set_lamp", "set_lmap"], ping_seconds=0.05)], max_result_chars=4000
    )
    await box.start(wait_seconds=5)
    try:
        await asyncio.sleep(0.5)  # several refreshes
    finally:
        await box.aclose()
    warnings = [r.getMessage() for r in caplog.records if "does not have" in r.getMessage()]
    assert len(warnings) == 1


async def test_a_tool_left_out_cannot_be_called_even_by_its_own_name():
    import dataclasses

    from jarvis_orchestrator.tools import Toolbox

    server = _server(["set_lamp"])
    box = Toolbox(servers=[server], max_result_chars=4000)
    await box.start(wait_seconds=5)
    try:
        allowed = server.tools()[0]
        ok, text = await server.call(
            dataclasses.replace(allowed, remote_name="add"), {"a": 1, "b": 2}
        )
    finally:
        await box.aclose()
    assert not ok and "3" not in text


@pytest.mark.parametrize("only", ["[]", '[""]', '"set_lamp"', "[1]"])
def test_a_list_that_cannot_be_meant_is_refused(tmp_path, only):
    path = tmp_path / "tools.toml"
    path.write_text(f'[servers.demo]\ncommand = "x"\nonly = {only}\n')
    with pytest.raises(ToolConfigError):
        load_server_configs(path)


# --- a token kept in a file


def _token(tmp_path, content: bytes | None):
    from jarvis_orchestrator.tools import _token_from

    path = tmp_path / "token"
    if content is not None:
        path.write_bytes(content)
    return _token_from(str(path))


def test_the_token_is_what_the_file_holds(tmp_path):
    assert _token(tmp_path, b"  abc.DEF-123_x\n") == "abc.DEF-123_x"


@pytest.mark.parametrize(
    "content",
    [None, b"", b"  \n", b"two tokens", b"line\nline", b"caf\xc3\xa9", b"\xff\xfe", b"x" * 9000],
)
def test_a_file_that_is_not_one_token_is_refused_without_showing_it(tmp_path, content):
    with pytest.raises(ToolConfigError) as caught:
        _token(tmp_path, content)
    message = str(caught.value)
    assert "token_file" in message and str(tmp_path) not in message
    assert "two tokens" not in message and "line" not in message
    # Nor does the error carry another that held the path or the bytes.
    assert caught.value.__cause__ is None and caught.value.__context__ is None


@pytest.mark.parametrize(
    "lines",
    [
        'command = "x"\ntoken_file = "t"',
        'url = "http://h/mcp"\ntoken_file = "t"\ntoken_env = "T"',
        'url = "http://h/mcp"\ntoken_file = " "',
    ],
)
def test_a_token_file_in_the_wrong_place_is_refused(tmp_path, lines):
    path = tmp_path / "tools.toml"
    path.write_text(f"[servers.demo]\n{lines}\n")
    with pytest.raises(ToolConfigError):
        load_server_configs(path)
