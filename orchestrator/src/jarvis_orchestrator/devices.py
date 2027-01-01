"""What the devices in the home are called.

Home Assistant's tools find a device by its exact name, or by area and kind.
The model knows neither, so "the ceiling lights" is sent as the lights in an
area called Ceiling, and nothing is found. This keeps a list of names and
areas, read from Home Assistant's own live-context tool every few minutes,
and the orchestrator uses it to put that one call right (SPEC.md, 6.4).

The list is not put in the prompt. That was measured: with it the model
found the ceiling lights five times in ten, and took "the lamp" for a device
with Lamp in its name ten times in ten.

The list is read in the background, never while someone waits for an answer,
and a read that fails leaves the last list in place.
"""

import asyncio
import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

log = logging.getLogger(__name__)

# The tool Home Assistant's server offers, under whatever the server is called here.
LIVE_CONTEXT = "GetLiveContext"
# As many as are kept; a home with more has the rest left out.
MAX_DEVICES = 2000
# Read no further than this into an answer, however long it is.
_MAX_CHARS = 200_000


@dataclass(frozen=True)
class Device:
    name: str
    area: str
    domain: str


def parse_live_context(text: str) -> list[Device]:
    """The devices in what Home Assistant's live-context tool answers.

    The answer is JSON holding a block of text, one device after another:

        - names: Kitchen Lights
          domain: light
          state: 'on'
          areas: Kitchen

    Anything that is not such a block gives no devices, never an error.
    """
    text = text[:_MAX_CHARS]
    try:
        loaded = json.loads(text)
    except ValueError:
        loaded = None
    if isinstance(loaded, dict) and isinstance(loaded.get("result"), str):
        text = loaded["result"]
    devices: list[Device] = []
    seen: set[str] = set()
    current: dict[str, str] | None = None

    def keep(found: dict[str, str] | None) -> None:
        name = (found or {}).get("names", "")
        if name and name.casefold() not in seen:
            seen.add(name.casefold())
            devices.append(Device(name, found.get("areas", ""), found.get("domain", "")))

    for line in text.splitlines():
        if line.startswith("- "):
            keep(current)
            current, line = {}, "  " + line[2:]
        if current is None or not line.startswith("  ") or line.startswith("   "):
            # Before the first device, or a line under one of its attributes.
            continue
        key, colon, value = line.strip().partition(":")
        if colon and key in ("names", "areas", "domain"):
            # The first of several names or areas; they are separated by commas.
            current.setdefault(key, _unquoted(value).split(",")[0].strip())
    keep(current)
    return devices[:MAX_DEVICES]


def named_not_in(devices: Sequence[Device], arguments: dict[str, Any]) -> dict[str, Any]:
    """Puts right a call that takes the first word of a device's name for an
    area: "the ceiling lights" sent as the lights in the area Ceiling.

    Only when it cannot be what was meant and there is one thing it can be:
    no area is called that, and exactly one device of that kind has a name
    that starts with it. The call then names that device. Anything else is
    returned as it came.
    """
    area, name = arguments.get("area"), arguments.get("name")
    if not devices or not isinstance(area, str) or not area.strip() or name:
        return arguments
    said = " ".join(area.casefold().split())
    if any(said == device.area.casefold() for device in devices):
        return arguments
    given = arguments.get("domain")
    domains = {given} if isinstance(given, str) else set(given or ())
    found = [
        device
        for device in devices
        if (device.name.casefold() == said or device.name.casefold().startswith(said + " "))
        and (not domains or device.domain in domains)
    ]
    if len(found) != 1:
        return arguments
    named = {key: value for key, value in arguments.items() if key != "area"}
    named["name"] = found[0].name
    return named


def _unquoted(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        value = value[1:-1].replace("''", "'")
    return value


class Devices:
    """The list, and the task that keeps it fresh."""

    def __init__(self, toolbox: Any, *, refresh_seconds: float) -> None:
        self._toolbox = toolbox
        self._refresh_seconds = refresh_seconds
        self._known: tuple[Device, ...] = ()
        self._task: asyncio.Task[None] | None = None
        self._failing = False

    def known(self) -> tuple[Device, ...]:
        return self._known

    async def refresh(self) -> bool:
        """Reads the list once. False when there was nothing to read it from
        or the read failed; the last list is kept either way."""
        found = [
            (server, tool)
            for server, tool in self._toolbox.snapshot().tools.values()
            # By the name the server gives it, which Home Assistant prefixes.
            if tool.remote_name.split("__")[-1] == LIVE_CONTEXT
        ]
        if not found:
            return False
        server, tool = found[0]
        worked, text = await server.call(tool, {})
        devices = parse_live_context(text) if worked else []
        if not worked:
            if not self._failing:
                log.warning("the list of devices could not be read; the last one is kept")
            self._failing = True
            return False
        self._failing = False
        if len(devices) != len(self._known):
            log.info("devices known by name: %d", len(devices))
        self._known = tuple(devices)
        return True

    def start(self) -> None:
        if self._task is None and self._refresh_seconds > 0:
            self._task = asyncio.create_task(self._run(), name="devices")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _run(self) -> None:
        while True:
            try:
                found = await self.refresh()
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 - the list is a help, never a reason to stop
                log.warning("reading the list of devices failed: %s", type(error).__name__)
                found = False
            # Until there is a first list, look again soon: the tool server
            # may still be connecting.
            soon = min(self._refresh_seconds, 5.0)
            await asyncio.sleep(self._refresh_seconds if found or self._known else soon)
