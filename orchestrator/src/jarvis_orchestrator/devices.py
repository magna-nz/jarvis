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
# A list longer than this, or an answer longer than that, is not used at
# all: half a list could make one device look like the only one of its name.
MAX_DEVICES = 2000
_MAX_CHARS = 400_000
_MAX_NAME = 100


@dataclass(frozen=True)
class Device:
    """One device: every name it answers to, every name of its area, its kind."""

    names: tuple[str, ...]
    areas: tuple[str, ...]
    domain: str


def _folded(text: str) -> str:
    return " ".join(text.casefold().split())


def parse_live_context(text: str) -> list[Device] | None:
    """The devices in what Home Assistant's live-context tool answers, or
    None when the answer cannot be relied on as the whole list.

    The answer is JSON holding a block of text, one device after another:

        - names: Lamp, Reading Lamp
          domain: light
          state: 'on'
          areas: Living Room, Lounge

    Two devices may have the same name; both are kept.
    """
    if len(text) > _MAX_CHARS:
        return None
    try:
        loaded = json.loads(text)
    except (ValueError, RecursionError):
        loaded = None
    if isinstance(loaded, dict) and isinstance(loaded.get("result"), str):
        text = loaded["result"]
    devices: list[Device] = []
    current: dict[str, tuple[str, ...]] | None = None

    def keep(found: dict[str, tuple[str, ...]] | None) -> None:
        if found and found.get("names"):
            domain = (found.get("domain") or ("",))[0]
            devices.append(Device(found["names"], found.get("areas", ()), domain))

    for line in text.splitlines():
        if line.startswith("- "):
            keep(current)
            current, line = {}, "  " + line[2:]
        if current is None or not line.startswith("  ") or line.startswith("   "):
            # Before the first device, or a line under one of its attributes.
            continue
        key, colon, value = line.strip().partition(":")
        if colon and key in ("names", "areas", "domain") and key not in current:
            parts = (part.strip() for part in _unquoted(value).split(","))
            current[key] = tuple(part for part in parts if _usable(part))
    keep(current)
    return devices if len(devices) <= MAX_DEVICES else None


def _usable(text: str) -> bool:
    """Text that can be sent on to a tool server: not empty, not long, and
    not half of a character."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return 0 < len(text) <= _MAX_NAME


def _unquoted(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        value = value[1:-1].replace("''", "'")
    return value


def named_not_in(devices: Sequence[Device], arguments: dict[str, Any]) -> dict[str, Any]:
    """Puts right a call that takes the first word of a device's name for an
    area: "the ceiling lights" sent as the lights in the area Ceiling.

    Only when it cannot be what was meant and there is one thing it can be:
    no area is called that, and exactly one device of that kind has a name
    that starts with it. The call then names that device. Anything else is
    returned as it came.
    """
    area = arguments.get("area")
    if not devices or not isinstance(area, str) or arguments.get("name") not in (None, ""):
        return arguments
    said = _folded(area)
    given = arguments.get("domain")
    domains = [given] if isinstance(given, str) else (given or [])
    if not said or not isinstance(domains, list) or not all(isinstance(d, str) for d in domains):
        return arguments
    if any(said == _folded(known) for device in devices for known in device.areas):
        return arguments
    found = [
        (device, name)
        for device in devices
        for name in device.names
        if (_folded(name) == said or _folded(name).startswith(said + " "))
        and (not domains or device.domain in domains)
    ]
    # One device, by one of its names.
    if len(found) != 1:
        return arguments
    named = {key: value for key, value in arguments.items() if key != "area"}
    named["name"] = found[0][1]
    return named


class Devices:
    """The list for each tool server that has one, and the task that keeps
    them fresh. A server's list is only ever used on calls to that server."""

    def __init__(self, toolbox: Any, *, refresh_seconds: float) -> None:
        self._toolbox = toolbox
        self._refresh_seconds = refresh_seconds
        self._known: dict[str, tuple[Device, ...]] = {}
        self._task: asyncio.Task[None] | None = None
        self._failing = False

    def known(self) -> dict[str, tuple[Device, ...]]:
        return dict(self._known)

    async def refresh(self) -> bool:
        """Reads every list once. False when there was nothing to read one
        from or a read failed. A read that fails keeps that server's last
        list; a server that no longer offers the tool loses its list."""
        found = {
            server.name: (server, tool)
            for server, tool in self._toolbox.snapshot().tools.values()
            # By the name the server gives it, which Home Assistant prefixes.
            if tool.remote_name.split("__")[-1] == LIVE_CONTEXT
        }
        for gone in set(self._known) - set(found):
            del self._known[gone]
        failed = False
        for name, (server, tool) in found.items():
            worked, text = await server.call(tool, {})
            devices = parse_live_context(text) if worked else None
            if devices is None:
                failed = True
                if worked:
                    # Too much to rely on: better no list than part of one.
                    self._known.pop(name, None)
                continue
            if len(devices) != len(self._known.get(name, ())):
                log.info("devices known by name on %s: %d", name, len(devices))
            self._known[name] = tuple(devices)
        if failed and not self._failing:
            log.warning("a list of devices could not be read")
        self._failing = failed
        return bool(found) and not failed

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
