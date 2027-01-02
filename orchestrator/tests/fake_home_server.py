"""A tool server that behaves like Home Assistant's, for the tests.

Home Assistant's own MCP server offers tools with these names and arguments,
and is as particular as this about them: `name` must be what a device is
called, not the kind of thing it is, and a request for "the light" in a room
is an `area` and a `domain` with no name at all. Whether the model copes with
that is what the live tests are for.

The devices and their states live in the JSON file named by HOME_STATE_FILE,
read and written on every call, so a test can set the house up beforehand and
look at it afterwards without asking the model.

Over stdio:   HOME_STATE_FILE=... python tests/fake_home_server.py
"""

import json
import os
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

# name -> area, domain, state
HOUSE = {
    "Kitchen Lights": {"area": "Kitchen", "domain": "light", "state": "on"},
    "Bed Light": {"area": "Bedroom", "domain": "light", "state": "on"},
    "Ceiling Lights": {"area": "Living Room", "domain": "light", "state": "on"},
    "Reading Lamp": {"area": "Living Room", "domain": "light", "state": "on"},
    "Desk Fan": {"area": "Bedroom", "domain": "fan", "state": "on"},
}


def _state_file() -> Path:
    return Path(os.environ["HOME_STATE_FILE"])


def read_house() -> dict[str, dict[str, str]]:
    return json.loads(_state_file().read_text())


def write_house(house: dict[str, dict[str, str]]) -> None:
    _state_file().write_text(json.dumps(house))


def _matching(
    house: dict[str, dict[str, str]],
    name: str | None,
    area: str | None,
    domain: list[str] | None,
) -> list[str]:
    """The devices a call means, found the way Home Assistant finds them."""
    given = ", ".join(
        f"{label} '{value}'" if isinstance(value, str) else f"{label} {' '.join(value)}"
        for label, value in (("given name", name), ("area", area), ("domains", domain))
        if value
    )
    if area and area.casefold() not in {d["area"].casefold() for d in house.values()}:
        raise ToolError(f"The area does not exist ({given})")
    found = [
        device
        for device, about in house.items()
        if (not name or device.casefold() == name.casefold())
        and (not area or about["area"].casefold() == area.casefold())
        and (not domain or about["domain"] in domain)
    ]
    if not found:
        what = "the name" if name else "the request"
        raise ToolError(f"No entities matched {what} ({given})")
    return found


def _note(state: str, name: str | None, area: str | None, domain: list[str] | None) -> None:
    """Keeps what each call asked for, beside the state file, for whoever is
    working out why the model got one wrong."""
    with open(f"{_state_file()}.calls", "a") as calls:
        calls.write(json.dumps({"to": state, "name": name, "area": area, "domain": domain}) + "\n")


def _switch(state: str, name: str | None, area: str | None, domain: list[str] | None) -> str:
    house = read_house()
    _note(state, name, area, domain)
    found = _matching(house, name, area, domain)
    for device in found:
        house[device]["state"] = state
    write_house(house)
    done = [{"name": device, "type": "entity"} for device in found]
    return json.dumps(
        {"speech": {}, "response_type": "action_done", "data": {"success": done, "failed": []}}
    )


def _several(domain: str | list[str] | None) -> list[str] | None:
    """Home Assistant takes one domain as text or several as a list
    (`EnsureList` in its intent schema), so this does too."""
    return [domain] if isinstance(domain, str) else domain


def build_server() -> MCPServer:
    server = MCPServer("home-assistant", log_level="ERROR")

    @server.tool(
        name="intent__HassTurnOn",
        description=(
            "Turns on/opens/presses a device or entity. For locks, this performs a 'lock' "
            "action. Use for requests like 'turn on', 'activate', 'enable', or 'lock'."
        ),
    )
    def turn_on(
        name: str | None = None,
        area: str | None = None,
        floor: str | None = None,
        domain: str | list[str] | None = None,
    ) -> str:
        return _switch("on", name, area, _several(domain))

    @server.tool(
        name="intent__HassTurnOff",
        description=(
            "Turns off/closes a device or entity. For locks, this performs an 'unlock' "
            "action. Use for requests like 'turn off', 'deactivate', 'disable', or 'unlock'."
        ),
    )
    def turn_off(
        name: str | None = None,
        area: str | None = None,
        floor: str | None = None,
        domain: str | list[str] | None = None,
    ) -> str:
        return _switch("off", name, area, _several(domain))

    @server.tool(
        name="homeassistant__GetLiveContext",
        description=(
            "Provides real-time information about the CURRENT state, value, or mode of "
            "devices, sensors, entities, or areas. Use this tool for answering questions "
            "about current conditions (e.g., 'Is the light on?'). You may filter for devices "
            "by name, domain, and area."
        ),
    )
    def live_context(
        name: str | None = None,
        area: str | None = None,
        domain: str | list[str] | None = None,
    ) -> str:
        house = read_house()
        lines = ["Live Context: An overview of the areas and the devices in this smart home:"]
        for device, about in house.items():
            if name and name.casefold() not in device.casefold():
                continue
            if area and about["area"].casefold() != area.casefold():
                continue
            if domain and about["domain"] not in ([domain] if isinstance(domain, str) else domain):
                continue
            lines += [
                f"- names: {device}",
                f"  domain: {about['domain']}",
                f"  state: '{about['state']}'",
                f"  areas: {about['area']}",
            ]
        return json.dumps({"result": "\n".join(lines)})

    return server


if __name__ == "__main__":
    build_server().run("stdio")
