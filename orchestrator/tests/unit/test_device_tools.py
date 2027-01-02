"""Tools that find devices by name, area and domain, as Home Assistant's do.

They are not ours to shape, so the room cannot be filled in for them the way
it is for a tool that takes `room`. A small model makes two mistakes with
them again and again, and the orchestrator puts both right itself, because
no wording of the prompt made the model both reliable and safe.
"""

import json

import pytest

from jarvis_orchestrator.tools import (
    Toolbox,
    ToolServer,
    aim_at_devices,
    describe_tool,
    without_the_area,
)
from tests import fake_home_server

FINDER = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "area": {"type": "string"},
        "floor": {"type": "string"},
        "domain": {"type": "array", "items": {"type": "string"}},
    },
}
TOOL = describe_tool("home-assistant", "intent__HassTurnOff", "", FINDER)
OURS = describe_tool(
    "demo",
    "set_lamp",
    "",
    {"type": "object", "properties": {"name": {}, "area": {}, "domain": {}, "room": {}}},
)
PLAIN = describe_tool(
    "demo", "add", "", {"type": "object", "properties": {"name": {"type": "string"}}}
)


def test_a_tool_is_known_by_its_arguments():
    assert TOOL.finds_devices and TOOL.domain_is_list
    assert not OURS.finds_devices and not PLAIN.finds_devices


@pytest.mark.parametrize("word", ["lamp", "Lamp", " LIGHT ", "lights", "Lamps"])
def test_a_kind_of_thing_given_as_a_name_becomes_the_lights_in_the_room(word):
    assert aim_at_devices(TOOL, {"name": word}, "Kitchen") == {
        "area": "Kitchen",
        "domain": ["light"],
    }


def test_an_area_the_model_gave_is_kept_over_the_room():
    sent = {"name": "lights", "area": "Bedroom", "domain": ["light"]}
    assert aim_at_devices(TOOL, sent, "Kitchen") == {"area": "Bedroom", "domain": ["light"]}


def test_a_domain_that_is_not_the_words_own_leaves_the_call_alone():
    """ "Lights" with the domain "switch" must not become every switch there."""
    sent = {"name": "lights", "area": "Kitchen", "domain": ["switch"]}
    assert aim_at_devices(TOOL, sent, "Kitchen") == sent
    assert aim_at_devices(TOOL, {"name": "lamp", "domain": ["light", "fan"]}, "Hall") == {
        "name": "lamp",
        "domain": ["light", "fan"],
    }


def test_a_tool_without_a_domain_is_not_one_of_these():
    schema = {"type": "object", "properties": {"name": {}, "area": {}}}
    assert not describe_tool("demo", "find", "", schema).finds_devices


def test_with_no_room_and_no_area_nothing_is_changed():
    """A domain alone would be every light in the house."""
    sent = {"name": "lamp", "domain": ["light"]}
    assert aim_at_devices(TOOL, sent, None) == sent
    assert aim_at_devices(TOOL, sent, "") == sent


@pytest.mark.parametrize(
    "sent",
    [
        {"name": "Reading Lamp"},
        {"name": "Lamp Post", "area": "Garden"},
        {"area": "Kitchen", "domain": ["light"]},
        {"name": 3},
        {},
    ],
)
def test_anything_else_is_sent_as_the_model_gave_it(sent):
    assert aim_at_devices(TOOL, sent, "Kitchen") == sent


def test_other_tools_are_never_touched():
    sent = {"name": "lamp"}
    assert aim_at_devices(PLAIN, sent, "Kitchen") == sent
    assert aim_at_devices(OURS, sent, "Kitchen") == sent
    assert without_the_area(PLAIN, {"name": "x", "area": "y"}) is None


def test_a_single_domain_is_given_where_the_tool_takes_one():
    schema = json.loads(json.dumps(FINDER))
    schema["properties"]["domain"] = {"type": "string"}
    tool = describe_tool("home-assistant", "GetLiveContext", "", schema)
    assert aim_at_devices(tool, {"name": "lamp"}, "Den") == {"area": "Den", "domain": "light"}


def test_the_second_try_is_the_name_alone():
    sent = {"name": "Reading Lamp", "area": "Kitchen", "domain": ["light"]}
    assert without_the_area(TOOL, sent) == {"name": "Reading Lamp", "domain": ["light"]}
    kept = {"name": "Bed Light", "area": "Hall", "floor": "Up", "domain": ["fan"], "brightness": 40}
    assert without_the_area(TOOL, kept) == {
        "name": "Bed Light",
        "domain": ["fan"],
        "brightness": 40,
    }


def test_a_floor_is_not_enough_to_take_the_name_out():
    """The lights on a floor are most of a house."""
    sent = {"name": "lamp", "floor": "Ground"}
    assert aim_at_devices(TOOL, sent, None) == sent
    assert aim_at_devices(TOOL, sent, "Kitchen") == {
        "floor": "Ground",
        "area": "Kitchen",
        "domain": ["light"],
    }


@pytest.mark.parametrize(
    "sent",
    [
        {"name": "Reading Lamp"},
        {"area": "Kitchen", "domain": ["light"]},
        {"name": " ", "area": "x"},
    ],
)
def test_there_is_no_second_try_without_both_a_name_and_an_area(sent):
    """Above all not for an area alone: that would widen it to the house."""
    assert without_the_area(TOOL, sent) is None


# --- through a real tool server shaped like Home Assistant's


@pytest.fixture
async def home(tmp_path, monkeypatch):
    state = tmp_path / "house.json"
    state.write_text(json.dumps(fake_home_server.HOUSE))
    monkeypatch.setenv("HOME_STATE_FILE", str(state))
    server = ToolServer(
        "home-assistant", None, target=fake_home_server.build_server(), call_timeout_seconds=5,
        connect_timeout_seconds=5, retry_seconds=30,
    )  # fmt: skip
    box = Toolbox(servers=[server], max_result_chars=4000)
    await box.start(wait_seconds=5)

    def calls() -> list[dict]:
        log = tmp_path / "house.json.calls"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def off() -> set[str]:
        return {
            name for name, about in json.loads(state.read_text()).items() if about["state"] == "off"
        }

    try:
        yield box.snapshot(), off, calls
    finally:
        await box.aclose()


OFF = "home_assistant__intent_HassTurnOff"


async def test_the_lamp_from_a_room_switches_that_rooms_light_only(home):
    tools, off, _ = home
    result = await tools.call(
        OFF, '{"name": "Lamp", "area": "Bedroom", "domain": ["light"]}', room="Bedroom"
    )
    assert result.ok and off() == {"Bed Light"}


async def test_the_lamp_with_no_area_uses_the_room(home):
    tools, off, _ = home
    result = await tools.call(OFF, '{"name": "lamp"}', room="Kitchen")
    assert result.ok and off() == {"Kitchen Lights"}


async def test_a_named_device_given_the_wrong_room_is_still_found(home):
    tools, off, calls = home
    result = await tools.call(OFF, '{"name": "Reading Lamp", "area": "Kitchen"}', room="Kitchen")
    assert result.ok and off() == {"Reading Lamp"}
    assert len(calls()) == 2


async def test_a_device_that_does_not_exist_switches_nothing(home):
    tools, off, calls = home
    sent = '{"name": "Aquarium Heater", "area": "Kitchen", "domain": ["light"]}'
    result = await tools.call(OFF, sent, room="Kitchen")
    assert not result.ok and result.startswith("Error:") and off() == set()
    # The name with the area, then the name alone, and never the area alone.
    assert [(c["name"], c["area"]) for c in calls()] == [
        ("Aquarium Heater", "Kitchen"),
        ("Aquarium Heater", None),
    ]


async def test_a_call_that_works_is_made_once(home):
    tools, off, calls = home
    result = await tools.call(OFF, '{"name": "Bed Light", "area": "Bedroom"}', room="Kitchen")
    assert result.ok and off() == {"Bed Light"} and len(calls()) == 1


async def test_a_timeout_reported_by_the_tool_library_is_not_a_refusal(home, monkeypatch):
    """Its timeout is a kind of the error a refusal arrives as."""
    from mcp.shared.exceptions import MCPError, RequestTimeoutError

    from jarvis_orchestrator.tools import Refusal

    tools, _, _ = home
    server, tool = tools.tools[OFF]
    made = []
    timeout = RequestTimeoutError.__new__(RequestTimeoutError)
    MCPError.__init__(timeout, 408, "timed out")

    async def times_out(name, arguments):
        made.append(arguments)
        raise timeout

    monkeypatch.setattr(server._connection.client, "call_tool", times_out)
    worked, text = await server.call(tool, {"name": "Reading Lamp", "area": "Kitchen"})
    assert not worked and not isinstance(text, Refusal)
    made.clear()
    result = await tools.call(OFF, '{"name": "Reading Lamp", "area": "Kitchen"}', room="Kitchen")
    assert not result.ok and len(made) == 1


@pytest.mark.parametrize("failure", ["slow", "closed", "broken"])
async def test_a_call_that_timed_out_or_lost_its_connection_is_made_once(
    home, monkeypatch, failure
):
    import asyncio

    from mcp import ConnectionClosedError
    from mcp.shared.exceptions import MCPError

    tools, _, _ = home
    server, _tool = tools.tools[OFF]
    made = []

    async def fails(name, arguments):
        made.append(arguments)
        if failure == "slow":
            await asyncio.sleep(30)
        if failure == "closed":
            gone = ConnectionClosedError.__new__(ConnectionClosedError)
            MCPError.__init__(gone, -1, "closed")
            raise gone
        raise RuntimeError("the pipe broke")

    monkeypatch.setattr(server._connection.client, "call_tool", fails)
    monkeypatch.setattr(server, "_call_timeout", 0.2)
    result = await tools.call(OFF, '{"name": "Reading Lamp", "area": "Kitchen"}', room="Kitchen")
    assert not result.ok and len(made) == 1


async def test_a_call_that_was_not_answered_is_not_made_again(home, monkeypatch):
    """It may still be running: only a refusal from the server is retried."""
    tools, _, _ = home
    server, _tool = tools.tools[OFF]
    made = []

    async def unanswered(tool, arguments):
        made.append(arguments)
        return False, "the tool did not answer within 5 seconds"

    monkeypatch.setattr(server, "call", unanswered)
    result = await tools.call(OFF, '{"name": "Reading Lamp", "area": "Kitchen"}', room="Kitchen")
    assert not result.ok and len(made) == 1


# --- with the devices' names known


@pytest.fixture
async def named_home(home, tmp_path):
    """The same house, with the orchestrator knowing what is in it, and a
    second server that knows nothing."""
    from jarvis_orchestrator.devices import Devices

    tools, off, calls = home
    server = next(iter(tools.tools.values()))[0]
    box = Toolbox(servers=[server], max_result_chars=4000)
    devices = Devices(box, refresh_seconds=60)
    assert await devices.refresh()
    box.devices = devices.known
    return box, devices, off, calls


async def test_a_device_whose_name_was_taken_for_an_area_is_switched(named_home):
    box, _, off, calls = named_home
    result = await box.call(OFF, '{"area": "Ceiling", "domain": ["light"]}', room="Kitchen")
    assert result.ok and off() == {"Ceiling Lights"}
    assert calls() == [{"to": "off", "name": "Ceiling Lights", "area": None, "domain": ["light"]}]


async def test_the_other_corrections_work_as_before_with_the_names_known(named_home):
    box, _, off, _ = named_home
    # "The lamp" in the kitchen: the lights in the kitchen.
    assert (await box.call(OFF, '{"name": "Lamp"}', room="Kitchen")).ok
    assert off() == {"Kitchen Lights"}
    # A device by name, with the room the model added: the name alone.
    assert (await box.call(OFF, '{"name": "Reading Lamp", "area": "Kitchen"}', room="Kitchen")).ok
    assert off() == {"Kitchen Lights", "Reading Lamp"}
    # A real area stays an area.
    assert (await box.call(OFF, '{"area": "Bedroom", "domain": ["light"]}', room=None)).ok
    assert off() == {"Kitchen Lights", "Reading Lamp", "Bed Light"}


async def test_the_room_the_request_came_from_is_never_taken_for_a_name(named_home):
    """Someone in a room with no devices says "the lamp". The room was not
    their word for a device, whatever is called that."""
    box, _, off, calls = named_home
    result = await box.call(OFF, '{"name": "Lamp"}', room="Reading")
    assert not result.ok and off() == set()
    assert calls()[-1]["area"] == "Reading" and calls()[-1]["name"] is None


async def test_the_room_the_model_passed_as_it_was_told_to_is_not_a_name(named_home):
    box, _, off, calls = named_home
    result = await box.call(OFF, '{"area": "Reading", "domain": ["light"]}', room="Reading")
    assert not result.ok and off() == set()
    assert calls()[-1]["area"] == "Reading"


async def test_a_device_the_person_named_is_called_not_the_room_they_are_in(named_home):
    """ "Put the ceiling lights on", said in the bedroom: the model asks for
    the lights in the Bedroom (issue #90)."""
    box, _, off, calls = named_home
    asked = '{"area": "Bedroom", "domain": ["light"]}'
    tools = box.snapshot().hearing("Turn off the ceiling lights.")
    assert (await tools.call(OFF, asked, room="Bedroom")).ok
    assert off() == {"Ceiling Lights"}
    assert calls()[-1]["name"] == "Ceiling Lights" and calls()[-1]["area"] is None


async def test_without_what_was_said_the_room_is_what_is_called(named_home):
    box, _, off, _ = named_home
    asked = '{"area": "Bedroom", "domain": ["light"]}'
    assert (await box.snapshot().call(OFF, asked, room="Bedroom")).ok
    assert off() == {"Bed Light"}
    tools = box.snapshot().hearing("Turn off the lights.")
    assert (await tools.call(OFF, asked, room="Bedroom")).ok
    assert off() == {"Bed Light"}


async def test_what_was_said_reaches_the_tools_through_a_whole_turn(named_home):
    """The model sends exactly the call it sends when it gets this wrong."""
    from jarvis_orchestrator.sessions import SessionStore
    from jarvis_orchestrator.turn import Orchestrator
    from tests.fakes import FakeLLM

    box, _, off, calls = named_home
    asked = '{"area": "Bedroom", "domain": ["light"]}'
    llm = FakeLLM([(OFF, asked)], "Done.", [(OFF, asked)], "Done.")
    jarvis = Orchestrator(
        llm, SessionStore(idle_seconds=300, max_exchanges=10, max_count=100), tools=box
    )
    await jarvis.converse("Turn off the ceiling lights.", room="Bedroom")
    assert off() == {"Ceiling Lights"}
    # The next turn is heard for itself: nothing is left over from the last.
    await jarvis.converse("Turn off the lights.", room="Bedroom")
    assert off() == {"Ceiling Lights", "Bed Light"}
    assert [call["name"] for call in calls()] == ["Ceiling Lights", None]


async def test_one_servers_names_are_not_used_on_another(named_home):
    import dataclasses

    box, devices, off, _ = named_home
    known = devices.known()["home-assistant"]
    tools = dataclasses.replace(box.snapshot(), devices={"another-server": known})
    result = await tools.call(OFF, '{"area": "Ceiling", "domain": ["light"]}', room=None)
    assert not result.ok and "area does not exist" in result and off() == set()
    tools = dataclasses.replace(tools, devices={"home-assistant": known})
    assert (await tools.call(OFF, '{"area": "Ceiling", "domain": ["light"]}', room=None)).ok


async def test_a_list_is_not_used_once_its_server_stops_offering_the_tool(named_home):
    """Before the next read notices: the list belongs to what is offered now."""
    box, devices, off, _ = named_home
    server = box.servers[0]
    kept = server._connection.tools
    server._connection.tools = {
        name: tool for name, tool in kept.items() if "GetLiveContext" not in name
    }
    try:
        assert box.snapshot().devices == {}
        result = await box.call(OFF, '{"area": "Ceiling", "domain": ["light"]}', room=None)
        assert not result.ok and off() == set()
    finally:
        server._connection.tools = kept
    assert box.snapshot().devices.keys() == {"home-assistant"}


def test_one_domain_given_as_text_is_made_the_list_the_tool_takes():
    sent = {"area": "Kitchen", "domain": "light"}
    assert aim_at_devices(TOOL, sent, None) == {"area": "Kitchen", "domain": ["light"]}
    assert sent == {"area": "Kitchen", "domain": "light"}
    # With a kind of thing for a name too, both are put right.
    assert aim_at_devices(TOOL, {"name": "lamp", "domain": "light"}, "Kitchen") == {
        "area": "Kitchen",
        "domain": ["light"],
    }


def test_a_tool_whose_domain_is_text_keeps_it_as_text():
    schema = {
        "type": "object",
        "properties": {"name": {}, "area": {}, "domain": {"type": "string"}},
    }
    tool = describe_tool("other", "switch", "", schema)
    assert aim_at_devices(tool, {"area": "Kitchen", "domain": "light"}, None) == {
        "area": "Kitchen",
        "domain": "light",
    }


async def test_a_text_domain_reaches_the_server_as_a_list(home):
    tools, off, calls = home
    result = await tools.call(OFF, '{"area": "Kitchen", "domain": "light"}', room=None)
    assert result.ok, str(result)
    assert off() == {"Kitchen Lights"} and calls()[-1]["domain"] == ["light"]


def test_a_list_offered_as_one_of_is_still_a_list():
    domain = {"oneOf": [{"type": "array", "items": {"type": "string"}}, {"type": "null"}]}
    schema = {"type": "object", "properties": {"name": {}, "area": {}, "domain": domain}}
    tool = describe_tool("other", "switch", "", schema)
    assert aim_at_devices(tool, {"area": "Kitchen", "domain": "light"}, None)["domain"] == ["light"]


def test_an_empty_text_domain_is_no_domain():
    assert aim_at_devices(TOOL, {"name": "lamp", "domain": ""}, "Kitchen") == {
        "area": "Kitchen",
        "domain": ["light"],
    }
    assert aim_at_devices(TOOL, {"area": "Kitchen", "domain": ""}, None) == {
        "area": "Kitchen",
        "domain": "",
    }
