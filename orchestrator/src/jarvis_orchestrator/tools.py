"""Tools: the orchestrator as an MCP client (SPEC.md, section 5.3).

Each tool server in the configuration gets a connection that is kept open
and re-made if it breaks. The tools each one offers are described to the LLM,
and the LLM's calls are passed on. A server that is down costs its own tools
and nothing else.
"""

import asyncio
import copy
import dataclasses
import json
import logging
import os
import re
import sys
import tomllib
from collections.abc import Callable, Mapping, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol
from urllib.parse import urlsplit

from mcp import (
    Client,
    ConnectionClosedError,
    MCPError,
    SessionNotFoundError,
    StdioServerParameters,
)
from mcp.client.stdio import get_default_environment
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client
from mcp.shared.exceptions import RequestTimeoutError
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .devices import LIVE_CONTEXT, Device, named_in_words, named_not_in

log = logging.getLogger(__name__)

# The argument the orchestrator fills in itself (rule 3 of section 5.3).
ROOM_ARGUMENT = "room"

# What a tool may be called when offered to the LLM: the server, two
# underscores, the tool, in letters, digits and single underscores. The chat
# completions API allows more, but a call to a tool named otherwise can be
# lost without a word between the model and the server in front of it. With
# qwen3:8b on Ollama, measured: a hyphen anywhere in the name loses every
# call, and a second pair of underscores loses five calls in six.
_NAME_OK = re.compile(r"[A-Za-z0-9]+(_[A-Za-z0-9]+)*__[A-Za-z0-9]+(_[A-Za-z0-9]+)*\Z")
_NAME_MAX = 64
_NAME_BAD_RUN = re.compile(r"[^A-Za-z0-9]+")

# A tool list longer than this means something is wrong with the server.
_MAX_TOOLS_PER_SERVER = 200


class ToolConfigError(Exception):
    """The tool server configuration could not be used. Safe to show."""


class ServerConfig(BaseModel):
    """One tool server: either a command to run, or an address to call."""

    model_config = ConfigDict(extra="forbid")

    # A local process, spoken to over its standard input and output.
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    cwd: str | None = None

    # A server reached over HTTP.
    url: str | None = None
    # The name of an environment variable holding a bearer token. The token
    # itself never goes in the file.
    token_env: str | None = None
    # Or the path of a file holding nothing but the token, for a token made
    # by a script rather than typed by a person. Relative to where the
    # orchestrator runs.
    token_file: str | None = None

    # The server's own names for the only tools to offer. Without it, every
    # tool the server has is offered. Fewer tools means a shorter prompt and a
    # small model choosing better.
    only: list[str] | None = None

    @model_validator(mode="after")
    def _one_kind(self) -> "ServerConfig":
        # None of these messages repeats a value: a token pasted into the
        # wrong place must not end up in a log.
        command = (self.command or "").strip()
        url = (self.url or "").strip()
        if bool(command) == bool(url) or (self.command is not None and self.url is not None):
            raise ValueError("needs exactly one of 'command' or 'url'")
        if self.token_env is not None and not _ENV_NAME.fullmatch(self.token_env):
            raise ValueError(
                "'token_env' must be the name of an environment variable, not the token itself"
            )
        if url:
            if not url.startswith(("http://", "https://")):
                raise ValueError("'url' must start with http:// or https://")
            try:
                parts = urlsplit(url)
                _ = parts.port
            except ValueError:
                raise ValueError("'url' is not a usable address") from None
            if not parts.hostname:
                raise ValueError("'url' must name a host")
            if "@" in parts.netloc:
                raise ValueError("'url' must not contain a user name or password; use 'token_env'")
            if "?" in url or "#" in url:
                raise ValueError("'url' must not have a query or a fragment; use 'token_env'")
            if self.args or self.env or self.cwd:
                raise ValueError("'args', 'env' and 'cwd' only go with 'command'")
        elif self.token_env is not None or self.token_file is not None:
            raise ValueError("'token_env' and 'token_file' only go with 'url'")
        if self.token_env is not None and self.token_file is not None:
            raise ValueError("needs at most one of 'token_env' and 'token_file'")
        if self.token_file is not None and not (
            self.token_file.strip()
            and len(self.token_file) <= 1024
            and "\x00" not in self.token_file
        ):
            raise ValueError("'token_file' must be the path of a file")
        if self.only is not None:
            if not self.only:
                raise ValueError("'only' must name at least one tool; leave it out to offer all")
            if len(self.only) > _MAX_TOOLS_PER_SERVER or any(
                not name.strip() or len(name) > 200 for name in self.only
            ):
                raise ValueError("'only' must be a list of tool names")
        return self

    @property
    def transport(self) -> Literal["stdio", "http"]:
        return "http" if (self.url or "").strip() else "stdio"


# Matched whole, with fullmatch: "$" would let a name end in a line break.
_SERVER_NAME = re.compile(r"(?=[a-z0-9-]{1,31}\Z)[a-z][a-z0-9]*(-[a-z0-9]+)*")
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")

# The keywords that let a JSON Schema say more about the same object.
_COMPOSING = ("allOf", "anyOf", "oneOf")
# A tool whose argument schema is longer than this as JSON is not offered: it
# would crowd everything else out of a small model's context.
_MAX_SCHEMA_CHARS = 8000
_MAX_COMPOSING_DEPTH = 32


def load_server_configs(path: Path) -> dict[str, ServerConfig]:
    """Reads the tool server file. Raises ToolConfigError if it is wrong."""
    try:
        with path.open("rb") as file:
            data = tomllib.load(file)
    except OSError as error:
        raise ToolConfigError(f"{path}: cannot be read: {error.strerror or error}") from error
    except UnicodeDecodeError as error:
        raise ToolConfigError(f"{path}: not valid UTF-8 text") from error
    except tomllib.TOMLDecodeError as error:
        raise ToolConfigError(f"{path}: not valid TOML: {error}") from error

    unknown = set(data) - {"servers"}
    if unknown:
        raise ToolConfigError(
            f"{path}: unknown section {sorted(unknown)[0]!r}; expected [servers.<name>]"
        )
    servers = data.get("servers", {})
    if not isinstance(servers, dict):
        raise ToolConfigError(f"{path}: 'servers' must be a table of [servers.<name>] sections")

    configs: dict[str, ServerConfig] = {}
    for name, body in servers.items():
        if not _SERVER_NAME.fullmatch(name):
            raise ToolConfigError(
                f"{path}: server name {name!r} must be lower-case letters and digits, in "
                "words joined by single hyphens, starting with a letter, at most 31 characters"
            )
        try:
            configs[name] = ServerConfig.model_validate(body)
        except ValidationError as error:
            first = error.errors()[0]
            where = ".".join(str(part) for part in first["loc"])
            reason = str(first["msg"]).removeprefix("Value error, ")
            detail = f"{where}: {reason}" if where else reason
            # Not chained: the original error carries the rejected value,
            # which may be a secret, and would print it in a traceback.
            raise ToolConfigError(f"{path}: [servers.{name}] {detail}") from None
    return configs


@dataclass(frozen=True)
class Tool:
    """One tool, as the LLM is told about it."""

    # The name the LLM uses: the server's name, two underscores, the tool's.
    name: str
    server: str
    remote_name: str
    description: str
    # The JSON Schema of its arguments, without the room.
    parameters: dict[str, Any]
    takes_room: bool
    room_required: bool
    # Whether it finds devices by name, area and domain, as Home Assistant's
    # tools do, and whether its domain is a list. See aim_at_devices.
    finds_devices: bool = False
    domain_is_list: bool = False

    def spec(self) -> dict[str, Any]:
        """The tool in the chat completions API's shape."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


def describe_tool(
    server: str, remote_name: str, description: str | None, schema: Any
) -> Tool | None:
    """A server's tool as the LLM will see it, or None if it cannot be offered."""
    # Each part in words joined by single underscores, so the one "__" is
    # where the server's part stops and two servers cannot offer one name.
    ours = _NAME_BAD_RUN.sub("_", server).strip("_")
    theirs = _NAME_BAD_RUN.sub("_", remote_name).strip("_")
    name = f"{ours}__{theirs}"
    if len(name) > _NAME_MAX or not _NAME_OK.match(name):
        return None
    try:
        parameters = copy.deepcopy(schema) if isinstance(schema, dict) else {}
        if parameters.get("type") != "object":
            parameters = {"type": "object", "properties": {}}
        if not isinstance(parameters.get("properties"), dict):
            parameters["properties"] = {}
        # Measured before the room is taken out as well as after, so nothing
        # hides in the part the LLM is not shown.
        _check_sendable(parameters)
        # The room is known from where the request came from. The LLM is not
        # shown the argument, so it cannot guess one.
        takes_room, room_required = _remove_room(parameters, depth=0, alternative=False)
        _check_sendable(parameters)
    except (TypeError, ValueError, RecursionError):
        # Something JSON cannot carry, too large, or too deeply nested.
        return None

    properties = parameters["properties"]
    domain = properties.get("domain")
    return Tool(
        name=name,
        server=server,
        remote_name=remote_name,
        description=" ".join((description or "").split())[:1000],
        parameters=parameters,
        takes_room=takes_room,
        room_required=room_required,
        finds_devices=not takes_room and {"name", "area", "domain"} <= properties.keys(),
        domain_is_list=isinstance(domain, dict) and _allows_list(domain),
    )


def _allows_list(schema: dict[str, Any]) -> bool:
    kinds = schema.get("type")
    if kinds == "array" or (isinstance(kinds, list) and "array" in kinds):
        return True
    return any(
        isinstance(option, dict) and option.get("type") == "array"
        for option in (*schema.get("anyOf", []), *schema.get("oneOf", []))
    )


# Words for a kind of device that a small model passes as if they were a
# device's name, and the domain each one means.
_KIND_WORDS = {"lamp": "light", "lamps": "light", "light": "light", "lights": "light"}


def aim_at_devices(tool: Tool, arguments: dict[str, Any], room: str | None) -> dict[str, Any]:
    """Puts right the mistakes a small model keeps making with a tool
    that finds devices by name, area and domain.

    It also passes one domain as text where the tool takes a list; that is
    made a list, whatever else is in the call.

    Asked for "the lamp", it passes the name "Lamp". No device is called
    that, so nothing is found. The person meant the lights where they are:
    the name comes out, the domain goes in, and the area is the one the model
    gave or else the room the request came from. With neither, nothing is
    changed: a domain alone would mean every light in the house.

    A tool of our own takes a `room` and is not touched; this is for tools
    that are not ours to shape.
    """
    if not tool.finds_devices:
        return arguments
    # One domain given as text where the tool takes a list of them: the
    # server would turn the call away for its shape alone.
    # (Empty text is no domain at all, and is left for what follows.)
    given = arguments.get("domain")
    if tool.domain_is_list and isinstance(given, str) and given.strip():
        arguments = {**arguments, "domain": [given]}
    name = arguments.get("name")
    domain = _KIND_WORDS.get(name.strip().casefold()) if isinstance(name, str) else None
    if domain is None:
        return arguments
    # Only an area narrows it enough. A floor is not relied on: a floor of
    # lights is most of a house.
    if not arguments.get("area") and not room:
        return arguments
    # A domain the model gave that is not the word's own is left as it is:
    # "lights" with the domain "switch" must not become every switch there.
    given = arguments.get("domain")
    if given and given != domain and given != [domain]:
        return arguments
    aimed = {key: value for key, value in arguments.items() if key != "name"}
    if not arguments.get("area"):
        aimed["area"] = room
    if not aimed.get("domain"):
        aimed["domain"] = [domain] if tool.domain_is_list else domain
    return aimed


def without_the_area(tool: Tool, arguments: dict[str, Any]) -> dict[str, Any] | None:
    """What to try when a tool that finds devices found none with a name and
    an area together, or None if there is nothing else to try.

    A small model adds the room it is in to a device it was given by name,
    and a device somewhere else is then not found. The name alone is tried:
    it can only reach a device that is really called that.
    """
    if not tool.finds_devices or not arguments.get("area"):
        return None
    if not isinstance(arguments.get("name"), str) or not arguments["name"].strip():
        return None
    # The domain stays: by name alone, "turn on" would also open a cover or
    # lock a lock that happened to have the name.
    return {k: v for k, v in arguments.items() if k not in ("area", "floor")}


class Refusal(str):
    """Why a tool call failed, when the server itself answered and said so.
    A plain string is a failure to reach it or to hear back in time."""


def _check_sendable(schema: dict[str, Any]) -> None:
    """Raises ValueError unless the schema can go to the LLM as it is."""
    as_json = json.dumps(schema, allow_nan=False, ensure_ascii=False)
    as_json.encode("utf-8")  # a lone surrogate is not text
    if len(as_json) > _MAX_SCHEMA_CHARS:
        raise ValueError("schema too large")


def _remove_room(schema: dict[str, Any], *, depth: int, alternative: bool) -> tuple[bool, bool]:
    """Takes the room argument out of a schema, wherever it declares it.

    A schema can declare an argument directly or inside allOf, anyOf or oneOf.
    Returns whether the room was declared at all, and whether it is required
    of every call: a room required by only one of several alternatives is not.
    A field called room inside some other argument is not touched. Raises
    ValueError if the schema is nested too deeply to be sure of.
    """
    declared = required_here = False
    properties = schema.get("properties")
    if isinstance(properties, dict) and ROOM_ARGUMENT in properties:
        del properties[ROOM_ARGUMENT]
        declared = True
    required = schema.get("required")
    if isinstance(required, list):
        if ROOM_ARGUMENT in required:
            declared = True
            required_here = not alternative
        kept = [name for name in required if isinstance(name, str) and name != ROOM_ARGUMENT]
        if kept:
            schema["required"] = kept
        else:
            del schema["required"]
    elif required is not None:
        del schema["required"]
    for keyword in _COMPOSING:
        parts = schema.get(keyword)
        if not isinstance(parts, list):
            continue
        if depth >= _MAX_COMPOSING_DEPTH:
            raise ValueError("schema composed too deeply")
        for part in parts:
            if isinstance(part, dict):
                inner_declared, inner_required = _remove_room(
                    part, depth=depth + 1, alternative=alternative or keyword != "allOf"
                )
                declared = declared or inner_declared
                required_here = required_here or inner_required
    return declared, required_here


class ToolResult(str):
    """What a tool call gave back, as the text for the LLM, with whether it
    worked. A string, so anything that only wants the text can ignore that."""

    ok: bool

    def __new__(cls, text: str, *, ok: bool) -> "ToolResult":
        result = super().__new__(cls, text)
        result.ok = ok
        return result

    def __getnewargs_ex__(self) -> tuple[tuple[str], dict[str, bool]]:
        # So it can be copied and pickled like the string it is.
        return (str(self),), {"ok": self.ok}


class Tools(Protocol):
    """What the turn loop needs from the tools, for one turn."""

    def specs(self) -> list[dict[str, Any]]:
        """The tools available now, in the chat completions API's shape."""
        ...

    async def call(self, name: str, arguments: str, *, room: str | None) -> str:
        """Runs one tool call and returns the text to give back to the LLM.

        Never raises for something the LLM can explain: an unknown tool, bad
        arguments, a tool that failed, a server that is down or slow all come
        back as a sentence starting with "Error:".
        """
        ...


@dataclass
class _Connection:
    client: Client
    tools: dict[str, Tool]


class ToolServer:
    """One tool server: its connection, kept alive, and the tools it offers."""

    def __init__(
        self,
        name: str,
        config: ServerConfig | None,
        *,
        call_timeout_seconds: float,
        connect_timeout_seconds: float,
        retry_seconds: float,
        ping_seconds: float | None = None,
        close_seconds: float = 10.0,
        target: Any = None,
        own_env: dict[str, str] | None = None,
    ) -> None:
        self.name = name
        self._config = config
        # Given to a server started as a process, under what its own section
        # of the file gives it.
        self._own_env = dict(own_env or {})
        self._only = frozenset(config.only) if config is not None and config.only else None
        # Names in 'only' the server turned out not to have, already warned of.
        self._missing_warned: frozenset[str] = frozenset()
        self._token_in_use: str | None = None
        # Tests pass a server object here to connect to it in-process.
        self._target = target
        self._call_timeout = call_timeout_seconds
        self._connect_timeout = connect_timeout_seconds
        self._retry_seconds = retry_seconds
        # How often an idle connection is checked, so a server that died
        # while nothing was calling it is noticed and reconnected.
        self._ping_seconds = ping_seconds if ping_seconds is not None else retry_seconds
        self._close_seconds = close_seconds
        self._connection: _Connection | None = None
        # Tool calls running now. The periodic check waits for none.
        self._active = 0
        self._attempted = asyncio.Event()
        self._broken = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self.last_error: str | None = None

    @property
    def connected(self) -> bool:
        return self._connection is not None

    def tools(self) -> list[Tool]:
        return list(self._connection.tools.values()) if self._connection else []

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name=f"tool-server-{self.name}")

    async def first_attempt(self) -> None:
        """Returns once the first connection attempt has succeeded or failed."""
        await self._attempted.wait()

    async def aclose(self) -> None:
        task, self._task = self._task, None
        self._connection = None
        if task is None:
            return
        # One cancel, then a bounded wait. A second cancel would interrupt the
        # MCP library while it is shutting a child process down, and a server
        # that will not let go must not hold up the orchestrator's own exit.
        task.cancel()
        # A little longer than the task gives its own connection to close.
        _, still_closing = await asyncio.wait({task}, timeout=self._close_seconds + 1)
        if still_closing:
            log.warning(
                "tool server %s did not close within %gs; leaving it",
                self.name,
                self._close_seconds,
            )

    async def _run(self) -> None:
        try:
            while True:
                self.last_error = await self._one_connection()
                self._connection = None
                self._attempted.set()
                log.warning(
                    "tool server %s is unavailable (%s); trying again in %gs",
                    self.name,
                    self.last_error,
                    self._retry_seconds,
                )
                await asyncio.sleep(self._retry_seconds)
        finally:
            self._connection = None
            self._attempted.set()

    async def _one_connection(self) -> str:
        """Holds one connection until it ends. Returns why it ended.

        An MCP connection must be opened and closed by the same task, and that
        task must be cancelled at most once: a second cancel lands while the
        library is stopping a child process and leaves the process running.
        So the connection lives in a task of its own, and everything that
        wants it gone (the connect timeout, shutdown) goes through here, where
        the one cancel is counted.
        """
        ready = asyncio.Event()
        holder = asyncio.create_task(
            self._hold_connection(ready), name=f"tool-connection-{self.name}"
        )
        told_to_stop = False
        try:
            waiting = asyncio.ensure_future(ready.wait())
            try:
                await asyncio.wait(
                    {holder, waiting},
                    timeout=self._connect_timeout,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                waiting.cancel()
            if not holder.done() and not ready.is_set():
                told_to_stop = True
                holder.cancel()
                await asyncio.wait({holder})
                return f"it did not connect within {self._connect_timeout:g} seconds"
            await asyncio.wait({holder})
        except asyncio.CancelledError:
            # Shutting down. Waiting does not pass a cancel on, so the holder
            # gets one only if it has not had one already.
            if not holder.done():
                if not told_to_stop:
                    holder.cancel()
                await asyncio.wait({holder}, timeout=self._close_seconds)
            if holder.done() and not holder.cancelled():
                holder.exception()  # seen, so it is not reported as lost
            raise
        if holder.cancelled():
            return "the connection was closed"
        error = holder.exception()
        if error is None:
            return "the connection was lost"
        if not isinstance(error, Exception | BaseExceptionGroup):
            raise error
        return _one_line(error)

    async def _hold_connection(self, ready: asyncio.Event) -> None:
        self._broken.clear()
        async with AsyncExitStack() as stack:
            client = await stack.enter_async_context(await self._open(stack))
            tools = await self._list_tools(client)
            self._connection = _Connection(client, tools)
            self.last_error = None
            ready.set()
            self._attempted.set()
            log.info("tool server %s connected: %d tools", self.name, len(tools))
            connection = self._connection
            while not self._broken.is_set():
                try:
                    async with asyncio.timeout(self._ping_seconds):
                        await self._broken.wait()
                except TimeoutError:
                    # Not while a call is running: a second request on the
                    # same connection could cost that call its answer.
                    if self._active == 0:
                        if self._token_replaced():
                            # A connection keeps the token it was made with,
                            # and a server may go on answering a revoked one
                            # with refusals that look like any other. So a
                            # new token in the file means a new connection.
                            log.info("tool server %s: its token changed; reconnecting", self.name)
                            self._connection = None
                            return
                        await self._check(connection)

    def _token_replaced(self) -> bool:
        """Whether the token file now holds a different token. A file that
        cannot be read just now is not a reason to drop a working connection."""
        config = self._config
        if config is None or not config.token_file or self._token_in_use is None:
            return False
        try:
            return _token_from(config.token_file) != self._token_in_use
        except ToolConfigError:
            # A file gone or unreadable just now is not a new token, and
            # the connection in hand still works.
            return False

    async def _check(self, connection: _Connection) -> None:
        """Asks an idle server for its tools again.

        This notices a server that has died, by raising, and picks up tools
        the server has added or removed. A server that is merely slow or
        refuses is left alone: only a connection that is certainly gone is
        worth dropping.
        """
        try:
            async with asyncio.timeout(self._call_timeout):
                tools = await self._list_tools(connection.client, fresh=True)
        except (TimeoutError, MCPError) as error:
            if isinstance(error, ConnectionClosedError | SessionNotFoundError):
                # Stop offering its tools now; closing it may take a while.
                if self._connection is connection:
                    self._connection = None
                raise
            return
        except BaseException:
            if self._connection is connection:
                self._connection = None
            raise
        connection.tools = tools

    def _stdio_parameters(self) -> StdioServerParameters:
        config = self._config
        assert config is not None and config.command is not None
        return StdioServerParameters(
            command=_beside_us(config.command.strip()),
            args=config.args,
            # Not the orchestrator's whole environment, which holds its own
            # keys and other servers' tokens: only the few variables a
            # program needs to start, plus what the file gives this server.
            env={**get_default_environment(), **self._own_env, **config.env},
            cwd=config.cwd,
        )

    async def _open(self, stack: AsyncExitStack) -> Any:
        if self._target is not None:
            # Tests pass a stand-in client, or a server to reach in-process.
            if hasattr(self._target, "list_tools") and hasattr(self._target, "__aenter__"):
                return self._target
            return Client(self._target, validate_tool_results=False)
        config = self._config
        assert config is not None
        if config.transport == "stdio":
            return Client(self._stdio_parameters(), validate_tool_results=False)
        assert config.url is not None
        headers = {}
        if config.token_env:
            token = os.environ.get(config.token_env, "").strip()
            if not token:
                # The name is not repeated: someone may have put the token
                # itself there.
                raise ToolConfigError("the environment variable named by 'token_env' is not set")
            headers["Authorization"] = f"Bearer {token}"
        elif config.token_file:
            self._token_in_use = _token_from(config.token_file)
            headers["Authorization"] = f"Bearer {self._token_in_use}"
        # This HTTP client is ours, so it is ours to close: the stack does
        # that when the connection ends.
        http_client = await stack.enter_async_context(create_mcp_http_client(headers=headers))
        # Results are passed to the LLM as text, so whether one matches the
        # schema its tool declared does not matter here.
        return Client(
            streamable_http_client(config.url.strip(), http_client=http_client),
            validate_tool_results=False,
        )

    async def _list_tools(self, client: Any, *, fresh: bool = False) -> dict[str, Tool]:
        tools: dict[str, Tool] = {}
        seen: set[str] = set()
        cursor: str | None = None
        while True:
            if fresh:
                # The library may answer from its own cache, which would say
                # nothing about whether the server is still there.
                page = await client.list_tools(cursor=cursor, cache_mode="bypass")
            else:
                page = await client.list_tools(cursor=cursor)
            for remote in page.tools:
                if self._only is not None and remote.name not in self._only:
                    continue
                seen.add(remote.name)
                tool = describe_tool(
                    self.name, remote.name, remote.description, remote.input_schema
                )
                if tool is not None and tool.name in tools:
                    tool = _renamed(tool, tools)
                if tool is None:
                    log.warning(
                        "tool server %s: tool %r cannot be offered", self.name, remote.name[:80]
                    )
                    continue
                tools[tool.name] = tool
                if len(tools) >= _MAX_TOOLS_PER_SERVER:
                    log.warning(
                        "tool server %s: only the first %d tools are used", self.name, len(tools)
                    )
                    return tools
            cursor = getattr(page, "next_cursor", None)
            if not cursor:
                self._warn_of_missing(seen)
                return tools

    def _warn_of_missing(self, seen: set[str]) -> None:
        """Says once when 'only' names a tool the server does not have: a
        misspelt name would otherwise just be a tool that never appears."""
        if self._only is None:
            return
        for name in sorted(self._only - seen - self._missing_warned):
            log.warning(
                "tool server %s: 'only' names %r, which the server does not have",
                self.name,
                name[:80],
            )
        self._missing_warned |= self._only - seen

    async def call(self, tool: Tool, arguments: dict[str, Any]) -> tuple[bool, str]:
        """Runs a tool. Returns whether it worked, and its text."""
        connection = self._connection
        if connection is None:
            return False, f"the {self.name} tools are not available right now"
        if self._only is not None and tool.remote_name not in self._only:
            return False, "that tool is not one this server is allowed to offer"
        self._active += 1
        try:
            async with asyncio.timeout(self._call_timeout):
                result = await connection.client.call_tool(tool.remote_name, arguments)
        except TimeoutError:
            return False, f"the tool did not answer within {self._call_timeout:g} seconds"
        except (ConnectionClosedError, SessionNotFoundError) as error:
            # The server has forgotten this session, or has gone.
            return self._lost(connection, error)
        except MCPError as error:
            # The server answered, with a refusal. The connection is fine.
            if isinstance(error, RequestTimeoutError):
                # Not a refusal: the server may still be doing it.
                return False, _one_line(error)
            return False, Refusal(_one_line(error))
        except Exception as error:  # noqa: BLE001 - whatever a broken connection raises
            return self._lost(connection, error)
        finally:
            self._active -= 1
        text = _result_text(result)
        return not result.is_error, Refusal(text) if result.is_error else text

    def _lost(self, connection: _Connection, error: BaseException) -> tuple[bool, str]:
        """A connection broke during a call: drop it and connect again.

        Only if it is still the current one. A call that was left running on
        an old connection must not take its replacement down with it.
        """
        # The kind of failure only: the text of some of these quotes the
        # tool's arguments or what it returned.
        log.warning("tool server %s failed during a call (%s)", self.name, type(error).__name__)
        log.debug("tool server %s: the failure was: %s", self.name, _one_line(error))
        if self._connection is connection:
            self._connection = None
            self._broken.set()
        return False, f"the {self.name} tools are not available right now"


# Far longer than any token, far shorter than a file opened by mistake.
_MAX_TOKEN_FILE_BYTES = 8192


def _beside_us(command: str) -> str:
    """One of the orchestrator's own tool servers, named bare, is run from
    where it is installed beside this program, so it is found however the
    orchestrator was started, on the PATH or not. Every other command is
    left exactly as the file gives it."""
    if not re.fullmatch(r"jarvis-tool-[a-z0-9-]+", command):
        return command
    ours = Path(sys.executable).parent / command
    return str(ours) if ours.is_file() and os.access(ours, os.X_OK) else command


def _token_from(path: str) -> str:
    """The token in a file. Read each time a connection is made, so a token
    that is replaced is picked up without a restart.

    No message here repeats the path or anything read: a token put where the
    path belongs, or a file that is not a token, must not end up in a log.
    """
    # Nothing is raised from inside the "except": the error caught there can
    # carry what was read, and would travel with whatever was raised.
    raw = None
    there = None
    try:
        there = Path(path).is_file()
        if there:
            with open(path, "rb") as file:
                raw = file.read(_MAX_TOKEN_FILE_BYTES + 1)
    except OSError:
        pass
    if there is False:
        raise ToolConfigError("the file named by 'token_file' is not there")
    if raw is None:
        raise ToolConfigError("the file named by 'token_file' cannot be read")
    if len(raw) > _MAX_TOKEN_FILE_BYTES:
        raise ToolConfigError("the file named by 'token_file' is too large to be a token")
    token = raw.strip()
    if not token or any(not 33 <= byte <= 126 for byte in token):
        raise ToolConfigError("the file named by 'token_file' does not hold one token")
    return token.decode("ascii")


def _renamed(tool: Tool, taken: dict[str, Tool]) -> Tool | None:
    """Two tools of one server can differ only in characters the API does not
    allow in a name. The later one gets a number on the end."""
    for number in range(2, 100):
        name = f"{tool.name}_{number}"
        if name not in taken:
            fits = len(name) <= _NAME_MAX and _NAME_OK.match(name)
            return dataclasses.replace(tool, name=name) if fits else None
    return None


def _result_text(result: Any) -> str:
    parts = [block.text for block in result.content if getattr(block, "type", "") == "text"]
    text = "\n".join(part for part in parts if part).strip()
    if not text and result.structured_content is not None:
        try:
            text = json.dumps(result.structured_content, ensure_ascii=False)
        except (TypeError, ValueError):
            text = ""
    return text


def _one_line(error: BaseException) -> str:
    if isinstance(error, BaseExceptionGroup) and error.exceptions:
        return _one_line(error.exceptions[0])
    text = " ".join(str(error).split()) or type(error).__name__
    return text[:200]


@dataclass
class Toolbox:
    """Every tool server, as one set of tools."""

    servers: list[Any] = field(default_factory=list)
    max_result_chars: int = 4000
    # What the devices are called just now; see devices.py.
    devices: Callable[[], Mapping[str, Sequence[Device]]] = dict

    @classmethod
    def from_configs(
        cls,
        configs: dict[str, ServerConfig],
        *,
        call_timeout_seconds: float,
        connect_timeout_seconds: float,
        retry_seconds: float,
        max_result_chars: int,
        own_env: dict[str, str] | None = None,
    ) -> "Toolbox":
        servers = [
            ToolServer(
                name,
                config,
                call_timeout_seconds=call_timeout_seconds,
                connect_timeout_seconds=connect_timeout_seconds,
                retry_seconds=retry_seconds,
                own_env=own_env,
            )
            for name, config in configs.items()
        ]
        return cls(servers=servers, max_result_chars=max_result_chars)

    async def start(self, *, wait_seconds: float) -> None:
        """Starts connecting, and waits a while for the first attempts.

        The orchestrator starts whether or not the servers answer: one that
        is down is tried again in the background.
        """
        for server in self.servers:
            server.start()
        if not self.servers:
            return
        attempts = [asyncio.ensure_future(server.first_attempt()) for server in self.servers]
        try:
            await asyncio.wait(attempts, timeout=wait_seconds)
        except BaseException:
            # Cancelled or failed part-way: leave nothing running behind.
            await self.aclose()
            raise
        finally:
            for attempt in attempts:
                attempt.cancel()

    async def aclose(self) -> None:
        await asyncio.gather(*(server.aclose() for server in self.servers))

    def status(self) -> dict[str, str]:
        return {
            server.name: "connected" if server.connected else "unavailable"
            for server in self.servers
        }

    def snapshot(self) -> "TurnTools":
        """The tools as they are now, fixed for the length of one turn."""
        tools = {tool.name: (server, tool) for server in self.servers for tool in server.tools()}
        # A server's list of devices counts only while it still offers the
        # tool the list was read from.
        listing = {
            server.name
            for server, tool in tools.values()
            if tool.remote_name.split("__")[-1] == LIVE_CONTEXT
        }
        devices = {name: known for name, known in self.devices().items() if name in listing}
        return TurnTools(tools=tools, max_result_chars=self.max_result_chars, devices=devices)

    def specs(self) -> list[dict[str, Any]]:
        return self.snapshot().specs()

    async def call(self, name: str, arguments: str, *, room: str | None) -> str:
        return await self.snapshot().call(name, arguments, room=room)


@dataclass(frozen=True)
class TurnTools:
    """The tools offered in one turn.

    A server can reconnect or change its tools while the LLM is thinking. A
    call made in this turn goes to the tool that was described to the LLM at
    its start, or fails: never to another tool that has since taken its name.
    """

    tools: dict[str, tuple[Any, Tool]]
    max_result_chars: int
    # What each server's devices are called, for putting a call right.
    devices: Mapping[str, Sequence[Device]] = field(default_factory=dict)
    # What the person said in this turn, for the same.
    said: str | None = None

    def hearing(self, said: str) -> "TurnTools":
        """The same tools, knowing what was said in the turn they are for."""
        return dataclasses.replace(self, said=said)

    def specs(self) -> list[dict[str, Any]]:
        return [tool.spec() for _, tool in self.tools.values()]

    async def call(self, name: str, arguments: str, *, room: str | None) -> ToolResult:
        found = self.tools.get(name)
        if found is None:
            text = f"Error: there is no tool called {name[:80]!r}."
            return ToolResult(text[: self.max_result_chars], ok=False)
        server, tool = found
        try:
            parsed = json.loads(arguments, parse_constant=_not_json) if arguments.strip() else {}
            # Strict JSON both ways: a number too large to hold parses as
            # infinity, and an escaped half of a surrogate pair is not text.
            json.dumps(parsed, allow_nan=False, ensure_ascii=False).encode("utf-8")
        except (ValueError, RecursionError):
            return ToolResult("Error: the arguments were not valid JSON.", ok=False)
        if not isinstance(parsed, dict):
            return ToolResult("Error: the arguments must be a JSON object.", ok=False)

        # Whatever the LLM put there, the room comes from the request.
        parsed.pop(ROOM_ARGUMENT, None)
        if tool.takes_room:
            if room:
                parsed[ROOM_ARGUMENT] = room
            elif tool.room_required:
                return ToolResult(
                    "Error: this needs a room, and the request did not say which room it came"
                    " from.",
                    ok=False,
                )

        # Only an area the model gave can be a device's name taken for a
        # room: one filled in from the request is where the person is.
        area_given = bool(parsed.get("area"))
        parsed = aim_at_devices(tool, parsed, room)
        if tool.finds_devices:
            known = self.devices.get(getattr(server, "name", ""), ())
            if area_given:
                parsed = named_not_in(known, parsed, room=room)
            # The person named one device and the model asked for a room of them.
            parsed = named_in_words(known, parsed, self.said, room=room)
        worked, text = await server.call(tool, parsed)
        if not worked and isinstance(text, Refusal):
            # Only after the server answered: a call that timed out may
            # still be running, and is not made a second time.
            again = without_the_area(tool, parsed)
            if again is not None:
                worked_again, text_again = await server.call(tool, again)
                if worked_again:
                    worked, text = True, text_again
        if not worked:
            text = f"Error: {text or 'the tool failed'}"
        return ToolResult(text[: self.max_result_chars] or "Done.", ok=worked)


def _not_json(constant: str) -> Any:
    """NaN and Infinity are accepted by Python's parser but are not JSON."""
    raise ValueError(f"{constant} is not JSON")
