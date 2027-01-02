"""Over HTTP, with a tool server shaped like Home Assistant's: the model is
told what the devices are called."""

import json
import sys
import time
from pathlib import Path

import httpx
import pytest

from jarvis_orchestrator.app import create_app
from jarvis_orchestrator.config import Settings
from tests.fake_home_server import HOUSE
from tests.fakes import FakeLLMServer, serve

TOOL_SERVER = Path(__file__).parent.parent / "fake_home_server.py"


def turn_off_ceiling(http: httpx.Client, fake: FakeLLMServer) -> str:
    """The model's usual call for "the ceiling lights". Returns what the
    tool answered."""
    fake.script = [
        {
            "tool_calls": [
                (
                    "home_assistant__intent_HassTurnOff",
                    json.dumps({"area": "Ceiling", "domain": ["light"]}),
                )
            ]
        },
        {"content": "Done."},
    ]
    http.post(
        "/v1/converse", json={"text": "turn off the ceiling lights", "room": "Kitchen"}
    ).raise_for_status()
    return fake.requests[-1]["messages"][-1]["content"]


def lights(state: Path) -> dict[str, str]:
    return {name: about["state"] for name, about in json.loads(state.read_text()).items()}


@pytest.fixture
def home(tmp_path):
    state = tmp_path / "house.json"
    state.write_text(json.dumps(HOUSE))
    config = tmp_path / "tools.toml"
    config.write_text(
        "[servers.home-assistant]\n"
        f"command = {json.dumps(sys.executable)}\n"
        f"args = [{json.dumps(str(TOOL_SERVER))}]\n"
        f"cwd = {json.dumps(str(TOOL_SERVER.parent.parent))}\n"
        f"env = {{ HOME_STATE_FILE = {json.dumps(str(state))} }}\n"
    )
    return state, config


def settings_for(tmp_path, llm_url: str, config: Path, **more) -> Settings:
    return Settings(
        _env_file=None,
        llm_base_url=f"{llm_url}/v1",
        tools_config=str(config),
        reminders_file=str(tmp_path / "reminders.db"),
        **more,
    )


def test_a_device_whose_name_was_taken_for_a_room_is_switched(tmp_path, home):
    state, config = home
    fake = FakeLLMServer()
    with serve(fake.app) as llm_url:
        settings = settings_for(tmp_path, llm_url, config, devices_refresh_seconds=0.2)
        with serve(create_app(settings)) as url, httpx.Client(base_url=url, timeout=30) as http:
            # The list is read in the background: until it is, the call fails
            # as it always did, and switches nothing.
            deadline = time.monotonic() + 20
            while "Error" in (answer := turn_off_ceiling(http, fake)):
                assert time.monotonic() < deadline, answer
                time.sleep(0.1)
            assert lights(state) == {name: "on" for name in HOUSE} | {"Ceiling Lights": "off"}
            # The list is not in the prompt, and neither is any device's name.
            assert all(
                "Ceiling Lights" not in request["messages"][0]["content"]
                for request in fake.requests
            )
            # A device added to the house is known without a restart.
            state.write_text(
                json.dumps(
                    json.loads(state.read_text())
                    | {"Ceiling Fan": {"area": "Hall", "domain": "fan", "state": "on"}}
                )
            )
            fake.script = [
                {
                    "tool_calls": [
                        (
                            "home_assistant__intent_HassTurnOff",
                            json.dumps({"area": "Ceiling", "domain": ["fan"]}),
                        )
                    ]
                },
                {"content": "Done."},
            ] * 100
            while lights(state)["Ceiling Fan"] == "on":
                assert time.monotonic() < deadline + 20
                http.post("/v1/converse", json={"text": "fan off"}).raise_for_status()
                time.sleep(0.1)


def test_the_list_can_be_turned_off(tmp_path, home):
    state, config = home
    fake = FakeLLMServer()
    with serve(fake.app) as llm_url:
        settings = settings_for(tmp_path, llm_url, config, devices_refresh_seconds=0)
        with serve(create_app(settings)) as url, httpx.Client(base_url=url, timeout=30) as http:
            time.sleep(0.5)
            assert "The area does not exist" in turn_off_ceiling(http, fake)
    assert lights(state) == {name: "on" for name in HOUSE}
