"""The list of what the devices are called, and how it gets into the prompt."""

import asyncio
import json

import pytest

from jarvis_orchestrator.devices import (
    Device,
    Devices,
    named_in_words,
    named_not_in,
    parse_live_context,
)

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
        Device(("Kitchen Lights",), ("Kitchen",), "light"),
        # Every name it answers to, and every name of its area.
        Device(("Lamp", "Reading Lamp"), ("Living Room", "Upstairs"), "light"),
        Device(("Dad's Fan",), (), "fan"),
        # Another device of the same name is another device.
        Device(("Kitchen Lights",), ("Hall",), "switch"),
    ]


@pytest.mark.parametrize(
    "answer",
    ["", "nothing here", "{}", "[1, 2]", '{"result": 5}', '{"result": "no devices"}',
     "- \n  :\n", "[" * 5000],
)  # fmt: skip
def test_an_answer_that_is_not_a_list_of_devices_gives_none(answer):
    assert parse_live_context(answer) == []


@pytest.mark.parametrize(
    "answer",
    [
        # A name too long to use, or half a character: that device cannot be
        # counted, so the others cannot be told to be the only ones.
        "- names: Desk Lamp\n- names: Desk " + "x" * 96,
        '{"result": "- names: Desk \\ud800"}',
        "- names: Lamp\n  areas: " + "x" * 101,
        None,
        5,
    ],
)
def test_an_answer_with_a_device_that_cannot_be_counted_is_not_used(answer):
    assert parse_live_context(answer) is None


@pytest.mark.parametrize(
    "answer", ["- names: A\n-    foo\n", "-    foo", "- names: A\n  attributes:\n-     x\n     y"]
)
def test_a_line_that_continues_nothing_is_passed_over(answer):
    assert parse_live_context(answer) in ([], [Device(("A",), (), "")])


def test_a_long_value_wrapped_onto_the_next_line_is_read_whole():
    answer = (
        "- names: Lamp, Standard Lamp, The Tall One, Desk\n    Lamp\n  domain: light\n"
        "  areas: Study, Office, Back\n    Room\n  attributes:\n    names: nobody\n"
    )
    assert parse_live_context(answer) == [
        Device(
            ("Lamp", "Standard Lamp", "The Tall One", "Desk Lamp"),
            ("Study", "Office", "Back Room"),
            "light",
        )
    ]


def test_a_list_too_long_to_be_whole_is_not_used():
    one = "- names: Light {}\n  domain: light\n"
    assert len(parse_live_context("".join(one.format(n) for n in range(2000)))) == 2000
    assert parse_live_context("".join(one.format(n) for n in range(2001))) is None
    # Counted before any is left out for having no name.
    assert parse_live_context("".join(one.format(n) for n in range(2000)) + "- x: y\n") is None
    assert parse_live_context("x" * 400_001) is None


def test_the_text_alone_is_read_too():
    assert parse_live_context("- names: Desk Fan\n  domain: fan\n  areas: Bedroom") == [
        Device(("Desk Fan",), ("Bedroom",), "fan")
    ]


def device(name: str, area: str, domain: str = "light") -> Device:
    return Device(tuple(name.split(", ")), tuple(area.split(", ")) if area else (), domain)


HOUSE = [
    device("Ceiling Lights", "Living Room"),
    device("Reading Lamp, Lamp", "Living Room"),
    device("Kitchen Lights", "Kitchen, Galley"),
    device("Desk Fan", "Bedroom", "fan"),
    device("Desk Lamp", "Bedroom"),
    device("Porch", "Outside"),
    # Two of the same name, and a device named after an area's other name.
    device("Hall Lamp", "Study"),
    device("Hall Lamp", "Attic"),
    device("Galley Lamp", "Cellar"),
    device("Front Room Spot", "Cellar"),
    device("Bulb", "Front  Room"),
    # One device with two names that both fit.
    device("Shed Lamp, Shed Light", "Garden"),
    device("Upstairs Hall Light", "Landing"),
    device("Dining Room Lamp", "Dining Room"),
    device("Garage Door", "", "cover"),
]


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        # "The ceiling lights", sent as the lights in an area called Ceiling.
        ({"area": "Ceiling", "domain": ["light"]}, {"name": "Ceiling Lights", "domain": ["light"]}),
        ({"area": " ceiling ", "domain": "light"}, {"name": "Ceiling Lights", "domain": "light"}),
        ({"area": "Reading"}, {"name": "Reading Lamp"}),
        ({"area": "porch", "floor": "x", "name": ""}, {"name": "Porch", "floor": "x"}),
        ({"area": "Ceiling", "name": None}, {"name": "Ceiling Lights"}),
        # Two devices start with it: the kind settles it, or nothing is changed.
        ({"area": "Desk", "domain": ["fan"]}, {"name": "Desk Fan", "domain": ["fan"]}),
        ({"area": "Desk"}, None),
        ({"area": "Hall"}, None),
        ({"area": "Shed"}, {"name": "Shed Lamp"}),
        ({"area": "Garage"}, {"name": "Garage Door"}),
        # More than one word is left of the name: a floor, or half of a
        # room's name, is not a device.
        ({"area": "Upstairs", "domain": ["light"]}, None),
        ({"area": "Dining"}, None),
        ({"area": "Front", "domain": ["light"]}, None),
        # A real area is what was meant, whatever is also called that, and
        # by any of its names, however it is spaced.
        ({"area": "Kitchen", "domain": ["light"]}, None),
        ({"area": "living room"}, None),
        ({"area": "Galley"}, None),
        ({"area": "Front Room"}, None),
        # Not the start of a whole word, not that kind, or nothing like it.
        ({"area": "Ceil"}, None),
        ({"area": "Lights"}, None),
        ({"area": "Ceiling", "domain": ["fan"]}, None),
        ({"area": "Garage", "domain": ["light"]}, None),
        # A name was given: the call already says which device.
        ({"area": "Ceiling", "name": "Lights"}, None),
        ({"area": "Ceiling", "name": False}, None),
        # Not arguments this can read: left for the tool to refuse.
        ({"area": "Ceiling", "domain": 1}, None),
        ({"area": "Ceiling", "domain": [{}]}, None),
        ({"area": "Ceiling", "domain": {"a": 1}}, None),
        ({"area": "Ceiling", "domain": False}, None),
        ({"area": "Ceiling", "domain": {}}, None),
        ({"area": "Ceiling", "domain": 0}, None),
        ({"area": ""}, None),
        ({"area": "   "}, None),
        ({"area": 5}, None),
        ({"domain": ["light"]}, None),
        ({}, None),
    ],
)
def test_a_device_name_taken_for_an_area_is_put_right(arguments, expected):
    before = dict(arguments)
    assert named_not_in(HOUSE, arguments) == (arguments if expected is None else expected)
    assert arguments == before


@pytest.mark.parametrize("arguments", [None, [], "area", 5])
def test_what_is_not_a_set_of_arguments_is_left_alone(arguments):
    assert named_not_in(HOUSE, arguments) is arguments


def test_the_room_the_request_came_from_is_a_room():
    arguments = {"area": "Reading", "domain": ["light"]}
    assert named_not_in(HOUSE, arguments, room=" reading ") is arguments
    assert named_not_in(HOUSE, arguments, room="Kitchen") == {
        "name": "Reading Lamp",
        "domain": ["light"],
    }


def test_with_no_list_nothing_is_changed():
    arguments = {"area": "Ceiling", "domain": ["light"]}
    assert named_not_in([], arguments) is arguments


IN_BEDROOM = {"area": "Bedroom", "domain": ["light"]}
CEILING = {"name": "Ceiling Lights", "domain": ["light"]}


@pytest.mark.parametrize(
    ("said", "arguments", "expected"),
    [
        ("Put the ceiling lights on.", IN_BEDROOM, CEILING),
        ("put the CEILING   lights on", IN_BEDROOM, CEILING),
        ("Turn on the ceiling-lights, please!", IN_BEDROOM, CEILING),
        ("Hey Jarvis, could you switch the ceiling lights off for me?", IN_BEDROOM, CEILING),
        ("Set the ceiling lights to 40 percent", IN_BEDROOM, CEILING),
        ("Are the ceiling lights on?", IN_BEDROOM, CEILING),
        # No area in the call, or text for the domain: all the same.
        ("ceiling lights off", {"domain": ["light"]}, CEILING),
        ("ceiling lights off", {"domain": "light"}, {"name": "Ceiling Lights", "domain": "light"}),
        # By any of its names, and the call gets the one that was said.
        ("the reading lamp please", IN_BEDROOM, {"name": "Reading Lamp", "domain": ["light"]}),
        # What else is in the call stays.
        ("dim the ceiling lights", {**IN_BEDROOM, "brightness": 40}, {**CEILING, "brightness": 40}),
        ("Turn the desk fan off.", {"area": "Bedroom", "domain": ["fan"]},
         {"name": "Desk Fan", "domain": ["fan"]}),
        # Not the whole name, or not as whole words.
        ("Put the ceiling light on.", IN_BEDROOM, None),
        ("Put the lights on.", IN_BEDROOM, None),
        ("the subceiling lights", IN_BEDROOM, None),
        ("ceiling and lights", IN_BEDROOM, None),
        # A kind of thing names no one device, though one answers to it.
        ("Turn on the lamp.", IN_BEDROOM, None),
        # Another kind of thing than the call is for.
        ("Turn the desk fan off.", IN_BEDROOM, None),
        # Two devices of the name, or two names said, of whatever kind.
        ("the hall lamp", IN_BEDROOM, None),
        ("the ceiling lights the desk lamp", IN_BEDROOM, None),
        ("Turn off the ceiling lights and the desk fan.", IN_BEDROOM, None),
        # Any word that is not part of asking for the one thing.
        ("Turn off everything except the ceiling lights.", IN_BEDROOM, None),
        ("Turn off the lights but not the ceiling lights.", IN_BEDROOM, None),
        ("All the lights and the ceiling lights.", IN_BEDROOM, None),
        ("The ceiling lights and the lights here.", IN_BEDROOM, None),
        ("Turn off the kitchen lights, leave the ceiling lights on.", IN_BEDROOM, None),
        ("Turn off the ceiling lights, then turn on the bedroom lights.", IN_BEDROOM, None),
        ("Turn off the kitchen ceiling lights.", IN_BEDROOM, None),
        ("Are any lights on besides the ceiling lights?", IN_BEDROOM, None),
        ("Don't turn off the ceiling lights.", IN_BEDROOM, None),
        ("Turn them off and turn on the ceiling lights.", IN_BEDROOM, None),
        ("Turn the ceiling lights back on.", IN_BEDROOM, None),
        # A place was said, though a device is named after it.
        ("Turn off the galley lamp.", IN_BEDROOM, None),
        ("Turn off the bedroom ceiling lights.", IN_BEDROOM, None),
        # No kind was really given.
        ("ceiling lights", {"area": "Bedroom", "domain": ""}, None),
        ("ceiling lights", {"area": "Bedroom", "domain": [""]}, None),
        ("ceiling lights " + "please " * 40, IN_BEDROOM, None),
        # The call is for somewhere other than where the person is.
        ("Turn off the ceiling lights.", {"area": "Kitchen", "domain": ["light"]}, None),
        ("Turn off the ceiling lights.", {"area": 5, "domain": ["light"]}, None),
        ("ceiling lights off", {"floor": "Up", "domain": ["light"]}, None),
        # The call already names a device, or says no kind.
        ("ceiling lights", {"name": "Desk Lamp", "domain": ["light"]}, None),
        ("ceiling lights", {"area": "Bedroom"}, None),
        ("ceiling lights", {"area": "Bedroom", "domain": []}, None),
        ("ceiling lights", {"area": "Bedroom", "domain": [1]}, None),
        ("ceiling lights", {"area": "Bedroom", "domain": {"a": 1}}, None),
        # Nothing was said, or not in words.
        ("", IN_BEDROOM, None),
        (None, IN_BEDROOM, None),
        (5, IN_BEDROOM, None),
    ],
)  # fmt: skip
def test_a_device_named_in_what_was_said_is_the_one_called(said, arguments, expected):
    before = dict(arguments)
    got = named_in_words(HOUSE, arguments, said, room=" bedroom ")
    assert got == (arguments if expected is None else expected)
    assert arguments == before


def test_an_area_in_the_call_counts_only_as_the_room_the_request_came_from():
    assert named_in_words(HOUSE, IN_BEDROOM, "ceiling lights off") is IN_BEDROOM
    assert named_in_words(HOUSE, IN_BEDROOM, "ceiling lights off", room="Kitchen") is IN_BEDROOM


def test_a_device_that_answers_to_a_kind_is_still_a_second_device():
    house = [device("Desk Lamp", "Study"), device("Floor Light, Lamp", "Hall")]
    assert named_in_words(house, IN_BEDROOM, "the desk lamp", room="Bedroom") is IN_BEDROOM


@pytest.mark.parametrize("names", ["Desk, Desk Lamp", "Desk Lamp, Desk"])
def test_the_longest_name_that_was_said_is_the_one_used(names):
    house = [device(names, "Study")]
    assert named_in_words(house, IN_BEDROOM, "turn off the desk lamp", room="Bedroom") == {
        "name": "Desk Lamp",
        "domain": ["light"],
    }


def test_a_name_that_is_part_of_a_longer_name_is_not_gone_by():
    house = [device("Ceiling Lights", "Kitchen"), device("Main Ceiling Lights", "Bedroom")]
    said = "Turn on the ceiling lights."
    assert named_in_words(house, IN_BEDROOM, said, room="Bedroom") is IN_BEDROOM


@pytest.mark.parametrize(
    "said",
    ["I like the ceiling lights on", "We have the ceiling lights on",
     "Turn on the ceiling lights at 7"],
)  # fmt: skip
def test_words_that_are_not_asking_for_it_now_change_nothing(said):
    assert named_in_words(HOUSE, IN_BEDROOM, said, room="Bedroom") is IN_BEDROOM


def test_an_area_sharing_a_word_with_a_device_does_not_hide_the_device():
    house = [*HOUSE, device("Nook Light", "Reading Nook")]
    assert named_in_words(house, IN_BEDROOM, "the reading lamp", room="Bedroom") == {
        "name": "Reading Lamp",
        "domain": ["light"],
    }


def test_with_no_list_what_was_said_changes_nothing():
    assert named_in_words([], IN_BEDROOM, "the ceiling lights", room="Bedroom") is IN_BEDROOM
    assert named_in_words(HOUSE, None, "the ceiling lights", room="Bedroom") is None


class FakeServer:
    def __init__(self, name="home-assistant"):
        self.name = name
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
    assert devices.known() == {}
    too_long = "x" * 400_001
    server.answers = [(True, ANSWER), (False, "no answer"), (True, "{}"), (True, ANSWER),
                      (True, too_long)]  # fmt: skip
    assert await devices.refresh() and len(devices.known()["home-assistant"]) == 4
    assert not await devices.refresh() and len(devices.known()["home-assistant"]) == 4
    # An answer with nothing in it is believed: the devices may be gone.
    assert await devices.refresh() and devices.known() == {"home-assistant": ()}
    # One that cannot be the whole list is not used, and nor is the old one.
    assert await devices.refresh()
    assert not await devices.refresh() and devices.known() == {}


async def test_a_server_that_stops_offering_the_tool_loses_its_list():
    server = FakeServer()
    toolbox = FakeToolbox(server)
    devices = Devices(toolbox, refresh_seconds=60)
    server.answers = [(True, ANSWER)]
    assert await devices.refresh() and devices.known()
    toolbox.names = ("set_lamp",)
    assert not await devices.refresh()
    assert devices.known() == {}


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
