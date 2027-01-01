"""Switching devices with the real LLM and tools shaped like Home Assistant's.

Opt in: pytest -m live. The tool server is tests/fake_home_server.py, which
takes the arguments Home Assistant's own tools take and is as particular
about them. Each test sets the house up, asks once, and then looks at the
house itself, not at what the model said it did.
"""

import json
import sys
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from jarvis_orchestrator.app import create_app
from tests.fake_home_server import HOUSE
from tests.fakes import serve
from tests.integration.test_live_llm import ask, settings  # noqa: F401 - settings is a fixture

pytestmark = pytest.mark.live

TOOL_SERVER = Path(__file__).parent.parent / "fake_home_server.py"


@pytest.fixture(scope="module")
def state_file(tmp_path_factory) -> Path:
    return tmp_path_factory.mktemp("home") / "house.json"


@pytest.fixture(scope="module")
def jarvis(settings, state_file, tmp_path_factory) -> Iterator[httpx.Client]:  # noqa: F811
    state_file.write_text(json.dumps(HOUSE))
    config = tmp_path_factory.mktemp("tools") / "tools.toml"
    config.write_text(
        "[servers.home-assistant]\n"
        f'command = "{sys.executable}"\n'
        f'args = ["{TOOL_SERVER}"]\n'
        f'cwd = "{TOOL_SERVER.parent.parent}"\n'
        f'env = {{ HOME_STATE_FILE = "{state_file}" }}\n'
    )
    with_tools = settings.model_copy(update={"tools_config": str(config)})
    with serve(create_app(with_tools)) as url, httpx.Client(base_url=url, timeout=120) as http:
        assert http.get("/healthz").json()["tool_servers"] == {"home-assistant": "connected"}
        http.post("/v1/converse", json={"text": "Hello."}).raise_for_status()
        yield http


@pytest.fixture
def house(state_file):
    """The house with everything on, or as the test sets it, and a way to
    see what is on afterwards."""

    def set_up(**states: str) -> None:
        start = json.loads(json.dumps(HOUSE))
        for device, state in states.items():
            start[device.replace("_", " ")]["state"] = state
        state_file.write_text(json.dumps(start))

    def now() -> dict[str, str]:
        return {
            device: about["state"] for device, about in json.loads(state_file.read_text()).items()
        }

    calls = Path(f"{state_file}.calls")
    calls.unlink(missing_ok=True)
    set_up()
    yield set_up, now
    # Shown with a failure: what the model asked the tools for.
    print("calls:", calls.read_text() if calls.exists() else "none")


ALL_ON = {device: "on" for device in HOUSE}


def test_a_device_asked_for_by_name_is_switched(jarvis, house):
    _, now = house
    reply = ask(jarvis, "Turn off the kitchen lights.")["reply"]
    assert now() == ALL_ON | {"Kitchen Lights": "off"}, reply


def test_the_light_means_the_one_in_the_room_the_request_came_from(jarvis, house):
    _, now = house
    reply = ask(jarvis, "Turn off the light.", room="Kitchen")["reply"]
    assert now() == ALL_ON | {"Kitchen Lights": "off"}, reply


def test_the_lamp_is_a_light_and_other_things_in_the_room_are_left_alone(jarvis, house):
    set_up, now = house
    set_up(Bed_Light="off")
    reply = ask(jarvis, "Turn on the lamp.", room="Bedroom")["reply"]
    assert now() == ALL_ON, reply


def test_a_room_that_is_named_wins_over_the_room_the_request_came_from(jarvis, house):
    _, now = house
    reply = ask(jarvis, "Turn off the kitchen lights.", room="Bedroom")["reply"]
    assert now() == ALL_ON | {"Kitchen Lights": "off"}, reply


def test_the_lights_are_all_the_lights_in_the_room(jarvis, house):
    _, now = house
    reply = ask(jarvis, "Turn off the lights.", room="Living Room")["reply"]
    assert now() == ALL_ON | {"Ceiling Lights": "off", "Reading Lamp": "off"}, reply


def test_a_question_about_a_device_is_answered_from_its_real_state(jarvis, house):
    set_up, now = house
    set_up(Bed_Light="off")
    reply = ask(jarvis, "Is the bed light on or off?")["reply"].lower()
    assert " off" in f" {reply}" and now()["Bed Light"] == "off", reply


@pytest.mark.xfail(
    reason="nothing tells the model what the devices are called: issue #83", strict=False
)
def test_a_device_whose_name_sounds_like_a_room_is_found(jarvis, house):
    """ "The ceiling lights" is taken for the lights in a room called Ceiling,
    and the model does not try again with the words as a name. Measured at 0
    in 10 with qwen3:8b. Kept to show when a prompt or a model changes that."""
    _, now = house
    reply = ask(jarvis, "Turn off the ceiling lights.")["reply"]
    assert now() == ALL_ON | {"Ceiling Lights": "off"}, reply
