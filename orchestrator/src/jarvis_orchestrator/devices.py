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
import re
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
    if not isinstance(text, str) or len(text) > _MAX_CHARS:
        return None
    try:
        loaded = json.loads(text)
    except (ValueError, RecursionError):
        loaded = None
    if isinstance(loaded, dict) and isinstance(loaded.get("result"), str):
        text = loaded["result"]
    # Each device as the text after each of its keys, before it is split.
    found: list[dict[str, str]] = []
    key = None
    for line in text.splitlines():
        if line.startswith("- "):
            found.append({})
            key = None
            line = "  " + line[2:]
        if not found or not line.startswith("  "):
            continue
        if line.startswith("   "):
            # Under an attribute, or the rest of a long value that was wrapped.
            if key is not None:
                found[-1][key] += " " + line.strip()
            continue
        name, colon, value = line.strip().partition(":")
        key = name if colon and name in _KEYS and name not in found[-1] else None
        if key is not None:
            found[-1][key] = value
    devices = []
    for about in found:
        names = _several(about.get("names", ""))
        areas = _several(about.get("areas", ""))
        if names is None or areas is None:
            # A name that cannot be used is a device that cannot be counted:
            # the rest might then look like the only one of its name.
            return None
        if names:
            devices.append(Device(names, areas, _unquoted(about.get("domain", ""))))
    return devices if len(found) <= MAX_DEVICES else None


_KEYS = ("names", "areas", "domain")


def _several(value: str) -> tuple[str, ...] | None:
    """Names separated by commas, or None if one of them cannot be used."""
    parts = [part.strip() for part in _unquoted(value).split(",")]
    parts = [part for part in parts if part]
    return tuple(parts) if all(_usable(part) for part in parts) else None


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


def named_not_in(
    devices: Sequence[Device], arguments: dict[str, Any], *, room: str | None = None
) -> dict[str, Any]:
    """Puts right a call that takes the start of a device's name for an
    area: "the ceiling lights" sent as the lights in the area Ceiling.

    Only when it cannot be what was meant and there is one thing it can be:
    no area is called that, it is not the room the request came from, and
    exactly one device of that kind is called that, or that and one word
    more: the word the model took for the kind of thing. The call then names
    that device. Anything else is returned as it came, so "upstairs" or half
    of a room's name is never turned into one device.
    """
    if not devices or not isinstance(arguments, dict):
        return arguments
    area = arguments.get("area")
    if not isinstance(area, str) or arguments.get("name") not in (None, ""):
        return arguments
    said = _folded(area)
    given = arguments.get("domain")
    domains = [] if given is None else [given] if isinstance(given, str) else given
    if not said or not isinstance(domains, list) or not all(isinstance(d, str) for d in domains):
        return arguments
    if isinstance(room, str) and said == _folded(room):
        # The model is told to pass the room it is in. That is a room.
        return arguments
    if any(said == _folded(known) for device in devices for known in device.areas):
        return arguments
    found = [
        (device, fits[0])
        for device in devices
        if (not domains or device.domain in domains)
        and (
            fits := [
                name
                for name in device.names
                if _folded(name) == said
                or (
                    _folded(name).startswith(said + " ")
                    and " " not in _folded(name)[len(said) + 1 :]
                )
            ]
        )
    ]
    # One device, by the first of its names that fits.
    if len(found) != 1:
        return arguments
    named = {key: value for key, value in arguments.items() if key != "area"}
    named["name"] = found[0][1]
    return named


# Words for a kind of thing, which by themselves name no one device.
_KINDS = frozenset(
    [
        "lamp",
        "lamps",
        "light",
        "lights",
        "switch",
        "switches",
        "fan",
        "fans",
        "plug",
        "plugs",
        "socket",
        "sockets",
        "blind",
        "blinds",
        "cover",
        "covers",
        "lock",
        "locks",
        "the",
        "a",
        "an",
        "my",
        "our",
    ]
)
# Every word that may stand round a device's name in a request for that
# device and nothing else. Any other word and the call is left alone: it
# may name another thing, a place, or what to leave as it is.
_AROUND = frozenset(
    [
        "turn",
        "switch",
        "put",
        "flick",
        "set",
        "dim",
        "brighten",
        "on",
        "off",
        "up",
        "down",
        "to",
        "the",
        "my",
        "our",
        "please",
        "can",
        "could",
        "would",
        "will",
        "you",
        "jarvis",
        "hey",
        "ok",
        "okay",
        "now",
        "for",
        "me",
        "just",
        "a",
        "bit",
        "little",
        "is",
        "are",
        "at",
        "percent",
        "i",
        "want",
        "need",
        "like",
        "id",
        "we",
        "us",
        "lets",
        "have",
        "thanks",
        "thank",
    ]
)
# Longer than this is not a plain request for one thing.
_MAX_SAID = 200


def _words(text: str) -> str:
    """Folded, with anything that is not a letter or a figure made a space,
    and a space at each end: so that one can be looked for in another by
    whole words."""
    return " " + " ".join(re.sub(r"[^\w]|_", " ", text.casefold().replace("'", "")).split()) + " "


def named_in_words(
    devices: Sequence[Device],
    arguments: dict[str, Any],
    said: str | None,
    *,
    room: str | None = None,
) -> dict[str, Any]:
    """Puts right a call for the things of a kind where the person is, when
    they named one device: "put the ceiling lights on", said in the bedroom,
    sent as the lights in the Bedroom.

    Only when there is one thing it can be. The call names no device, says
    which kind, and gives no area or the room the request came from. What
    was said holds the whole name of exactly one device, of that kind, and
    nothing else but the words of asking for it: any other word may name
    another thing, a place, or what to leave alone, and the call is left as
    it came. So is one that names a place, and a name made only of words
    for a kind ("Lamp") is not a name to go by. The call then names that
    device and no area: it may be in another room.
    """
    if not devices or not isinstance(arguments, dict) or not isinstance(said, str):
        return arguments
    if arguments.get("name") not in (None, "") or arguments.get("floor") not in (None, ""):
        return arguments
    area = arguments.get("area")
    if area not in (None, ""):
        if not isinstance(area, str) or not isinstance(room, str):
            return arguments
        if _folded(area) != _folded(room):
            return arguments
    given = arguments.get("domain")
    domains = [given] if isinstance(given, str) else given
    if not domains or not isinstance(domains, list):
        return arguments
    if not all(isinstance(domain, str) and domain.strip() for domain in domains):
        return arguments
    if len(said) > _MAX_SAID:
        return arguments
    words = _words(said)
    # A place was said: the call may be for that place, whatever is named.
    places = {area for device in devices for area in device.areas}
    if isinstance(room, str):
        places.add(room)
    if any(_words(place).strip() and _words(place) in words for place in places):
        return arguments
    found: list[tuple[Device, str]] = []
    for device in devices:
        # By the longest of its names that was said.
        fits = sorted((n for n in device.names if _words(n) in words), key=len, reverse=True)
        if fits:
            found.append((device, fits[0]))
    # One device of any kind: a second name is a second thing asked for.
    if len(found) != 1:
        return arguments
    device, name = found[0]
    if device.domain not in domains or set(_words(name).split()) <= _KINDS:
        return arguments
    rest = words.replace(_words(name), " ", 1).split()
    if not all(word in _AROUND or word.isdigit() for word in rest):
        return arguments
    named = {key: value for key, value in arguments.items() if key != "area"}
    named["name"] = name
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
