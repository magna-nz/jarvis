"""The list of what the devices are called, and how it gets into the prompt."""

import asyncio
import json

import pytest

from jarvis_orchestrator.devices import Device, Devices, named_not_in, parse_live_context

# As Home Assistant's tool answers, attributes and all.
ANSWER = json.dumps(
    {
        "success": True,
        "result": "Live Context: An overview of the areas and the devices in this smart home:\n"
        "- names: Kitchen Lights\n  domain: light\n  state: 'on'\n  areas: Kitchen\n"
        "  attributes:\n    brightness: '255'\n    names: not a device\n"
        "- names: Lamp, Reading Lamp\n  domain: light\n  state: 'off'\n"
        "  areas: Living Room, Upstairs\n"
        "- names: 'Dad''s Fan'\n  domain: fan\n  state: 'on'\n"
        "- names: Kitchen Lights\n  domain: switch\n  state: 'on'\n  areas: Hall\n",
    }
)


def test_the_devices_are_read_from_home_assistants_answer():
    assert parse_live_context(ANSWER) == [
        Device("Kitchen Lights", "Kitchen", "light"),
        # The first of several names and areas.
        Device("Lamp", "Living Room", "light"),
        Device("Dad's Fan", "", "fan"),
    ]


@pytest.mark.parametrize(
    "answer",
    ["", "nothing here", "{}", "[1, 2]", '{"result": 5}', '{"result": "no devices"}', "- \n  :\n"],
)
def test_an_answer_that_is_not_a_list_of_devices_gives_none(answer):
    assert parse_live_context(answer) == []


def test_the_text_alone_is_read_too():
    assert parse_live_context("- names: Desk Fan\n  domain: fan\n  areas: Bedroom") == [
        Device("Desk Fan", "Bedroom", "fan")
    ]


HOUSE = [
    Device("Ceiling Lights", "Living Room", "light"),
    Device("Reading Lamp", "Living Room", "light"),
    Device("Kitchen Lights", "Kitchen", "light"),
    Device("Desk Fan", "Bedroom", "fan"),
    Device("Desk Lamp", "Bedroom", "light"),
    Device("Porch", "Outside", "light"),
]


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        # "The ceiling lights", sent as the lights in an area called Ceiling.
        ({"area": "Ceiling", "domain": ["light"]}, {"name": "Ceiling Lights", "domain": ["light"]}),
        ({"area": " ceiling ", "domain": "light"}, {"name": "Ceiling Lights", "domain": "light"}),
        ({"area": "Reading"}, {"name": "Reading Lamp"}),
        ({"area": "porch", "floor": "x"}, {"name": "Porch", "floor": "x"}),
        # Two devices start with it: the kind settles it, or nothing is changed.
        ({"area": "Desk", "domain": ["fan"]}, {"name": "Desk Fan", "domain": ["fan"]}),
        ({"area": "Desk"}, None),
        # A real area is what was meant, whatever is also called that.
        ({"area": "Kitchen", "domain": ["light"]}, None),
        ({"area": "living room"}, None),
        # Not the start of a whole word, not that kind, or nothing like it.
        ({"area": "Ceil"}, None),
        ({"area": "Lights"}, None),
        ({"area": "Ceiling", "domain": ["fan"]}, None),
        ({"area": "Garage", "domain": ["light"]}, None),
        # A name was given: the call already says which device.
        ({"area": "Ceiling", "name": "Lights"}, None),
        ({"area": ""}, None),
        ({"area": 5}, None),
        ({"domain": ["light"]}, None),
        ({}, None),
    ],
)
def test_a_device_name_taken_for_an_area_is_put_right(arguments, expected):
    before = dict(arguments)
    assert named_not_in(HOUSE, arguments) == (arguments if expected is None else expected)
    assert arguments == before


def test_with_no_list_nothing_is_changed():
    arguments = {"area": "Ceiling", "domain": ["light"]}
    assert named_not_in([], arguments) is arguments


class FakeServer:
    def __init__(self):
        self.answers = []
        self.calls = 0

    async def call(self, tool, arguments):
        self.calls += 1
        assert arguments == {}
        answer = self.answers.pop(0) if self.answers else (False, "gone")
        if isinstance(answer, Exception):
            raise answer
        return answer


class FakeToolbox:
    def __init__(self, server, names=("homeassistant__GetLiveContext",)):
        self.server, self.names = server, names

    def snapshot(self):
        from types import SimpleNamespace

        return SimpleNamespace(
            tools={
                f"server__{name}": (self.server, SimpleNamespace(remote_name=name))
                for name in self.names
            }
        )


async def test_a_read_that_fails_keeps_the_last_list():
    server = FakeServer()
    devices = Devices(FakeToolbox(server), refresh_seconds=60)
    assert devices.known() == ()
    server.answers = [(True, ANSWER), (False, "the tool did not answer"), (True, "{}")]
    assert await devices.refresh() and len(devices.known()) == 3
    assert not await devices.refresh() and len(devices.known()) == 3
    # An answer with nothing in it is believed: the devices may be gone.
    assert await devices.refresh() and devices.known() == ()


async def test_without_the_tool_nothing_is_called():
    server = FakeServer()
    devices = Devices(
        FakeToolbox(server, names=("set_lamp", "GetLiveContextToo", "NotGetLiveContext")),
        refresh_seconds=60,
    )
    assert not await devices.refresh()
    assert server.calls == 0


async def test_it_keeps_reading_whatever_goes_wrong_and_stops_when_told():
    server = FakeServer()
    server.answers = [RuntimeError("broken"), (False, "not yet"), (True, ANSWER), (True, "{}")]
    devices = Devices(FakeToolbox(server), refresh_seconds=0.01)
    devices.start()
    devices.start()
    for _ in range(200):
        if server.calls >= 4:
            break
        await asyncio.sleep(0.01)
    await devices.stop()
    assert server.calls >= 4
    calls = server.calls
    await asyncio.sleep(0.05)
    assert server.calls == calls


async def test_zero_seconds_turns_it_off():
    server = FakeServer()
    devices = Devices(FakeToolbox(server), refresh_seconds=0)
    devices.start()
    await asyncio.sleep(0.02)
    await devices.stop()
    assert server.calls == 0
