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
import tomllib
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
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

log = logging.getLogger(__name__)

# The argument the orchestrator fills in itself (rule 3 of section 5.3).
ROOM_ARGUMENT = "room"

# What the chat completions API allows in a function name.
_NAME_OK = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_NAME_BAD_CHARS = re.compile(r"[^A-Za-z0-9_-]")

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

    @model_validator(mode="after")
    def _one_kind(self) -> "ServerConfig":
        # None of these messages repeats a value: a token pasted into the
        # wrong place must not end up in a log.
        command = (self.command or "").strip()
        url = (self.url or "").strip()
        if bool(command) == bool(url):
            raise ValueError("needs exactly one of 'command' or 'url'")
        if self.token_env is not None and not _ENV_NAME.match(self.token_env):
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
            if parts.username or parts.password:
                raise ValueError("'url' must not contain a user name or password; use 'token_env'")
            if "?" in url or "#" in url:
                raise ValueError("'url' must not have a query or a fragment; use 'token_env'")
            if self.args or self.env or self.cwd:
                raise ValueError("'args', 'env' and 'cwd' only go with 'command'")
        elif self.token_env is not None:
            raise ValueError("'token_env' only goes with 'url'")
        return self

    @property
    def transport(self) -> Literal["stdio", "http"]:
        return "http" if self.url else "stdio"


_SERVER_NAME = re.compile(r"^[a-z][a-z0-9-]{0,30}$")
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")

# The keywords that let a JSON Schema say more about the same object.
_COMPOSING = ("allOf", "anyOf", "oneOf")
# A tool whose argument schema is longer than this as JSON is not offered: it
# would crowd everything else out of a small model's context.
_MAX_SCHEMA_CHARS = 8000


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
        if not _SERVER_NAME.match(name):
            raise ToolConfigError(
                f"{path}: server name {name!r} must be lower-case letters, digits and hyphens, "
                "starting with a letter, at most 31 characters"
            )
        try:
            configs[name] = ServerConfig.model_validate(body)
        except ValidationError as error:
            first = error.errors()[0]
            where = ".".join(str(part) for part in first["loc"])
            reason = str(first["msg"]).removeprefix("Value error, ")
            detail = f"{where}: {reason}" if where else reason
            raise ToolConfigError(f"{path}: [servers.{name}] {detail}") from error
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
    name = f"{server}__{_NAME_BAD_CHARS.sub('_', remote_name)}"
    if not _NAME_OK.match(name):
        return None
    parameters = copy.deepcopy(schema) if isinstance(schema, dict) else {}
    if parameters.get("type") != "object":
        parameters = {"type": "object", "properties": {}}
    if not isinstance(parameters.get("properties"), dict):
        parameters["properties"] = {}

    # The room is known from where the request came from. The LLM is not
    # shown the argument, so it cannot guess one.
    takes_room, room_required = _remove_room(parameters, depth=0)

    try:
        as_json = json.dumps(parameters, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        return None  # something JSON cannot carry, such as an infinite number
    if len(as_json) > _MAX_SCHEMA_CHARS:
        return None

    return Tool(
        name=name,
        server=server,
        remote_name=remote_name,
        description=" ".join((description or "").split())[:1000],
        parameters=parameters,
        takes_room=takes_room,
        room_required=room_required,
    )


def _remove_room(schema: dict[str, Any], *, depth: int) -> tuple[bool, bool]:
    """Takes the room argument out of a schema, wherever it declares it.

    A schema can declare an argument directly or inside allOf, anyOf or oneOf.
    Returns whether the room was declared at all, and whether it was required.
    A field called room inside some other argument is not touched.
    """
    declared = required_here = False
    properties = schema.get("properties")
    if isinstance(properties, dict) and ROOM_ARGUMENT in properties:
        del properties[ROOM_ARGUMENT]
        declared = True
    required = schema.get("required")
    if isinstance(required, list):
        if ROOM_ARGUMENT in required:
            required_here = True
        kept = [name for name in required if isinstance(name, str) and name != ROOM_ARGUMENT]
        if kept:
            schema["required"] = kept
        else:
            del schema["required"]
    elif required is not None:
        del schema["required"]
    if depth < 8:
        for keyword in _COMPOSING:
            parts = schema.get(keyword)
            if isinstance(parts, list):
                for part in parts:
                    if isinstance(part, dict):
                        inner_declared, inner_required = _remove_room(part, depth=depth + 1)
                        declared = declared or inner_declared
                        required_here = required_here or inner_required
    return declared or required_here, required_here


class Tools(Protocol):
    """What the turn loop needs from the tools."""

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
    ) -> None:
        self.name = name
        self._config = config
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
        _, still_closing = await asyncio.wait({task}, timeout=self._close_seconds)
        if still_closing:
            log.warning(
                "tool server %s did not close within %gs; leaving it",
                self.name,
                self._close_seconds,
            )

    async def _run(self) -> None:
        # An MCP connection must be opened and closed by the same task, so
        # this one task owns it for the life of the orchestrator.
        while True:
            try:
                await self._hold_connection()
                self.last_error = "the connection was lost"
            except asyncio.CancelledError:
                raise
            except BaseException as error:  # noqa: BLE001 - includes exception groups
                task = asyncio.current_task()
                if task is not None and task.cancelling():
                    raise
                if not isinstance(error, Exception | BaseExceptionGroup):
                    raise
                self.last_error = _one_line(error)
            finally:
                self._connection = None
                self._attempted.set()
            log.warning(
                "tool server %s is unavailable (%s); trying again in %gs",
                self.name,
                self.last_error,
                self._retry_seconds,
            )
            await asyncio.sleep(self._retry_seconds)

    async def _hold_connection(self) -> None:
        self._broken.clear()
        async with AsyncExitStack() as stack:
            async with asyncio.timeout(self._connect_timeout):
                client = await stack.enter_async_context(await self._open(stack))
                tools = await self._list_tools(client)
            self._connection = _Connection(client, tools)
            self.last_error = None
            self._attempted.set()
            log.info("tool server %s connected: %d tools", self.name, len(tools))
            while not self._broken.is_set():
                try:
                    async with asyncio.timeout(self._ping_seconds):
                        await self._broken.wait()
                except TimeoutError:
                    await self._check(client)

    async def _check(self, client: Any) -> None:
        """Asks an idle server for its tools again.

        This notices a server that has died, by raising, and picks up tools
        the server has added or removed. A server that is merely slow or
        refuses is left alone: only a connection that is certainly gone is
        worth dropping.
        """
        try:
            async with asyncio.timeout(self._call_timeout):
                tools = await self._list_tools(client)
        except (ConnectionClosedError, SessionNotFoundError):
            raise
        except (TimeoutError, MCPError):
            return
        if self._connection is not None:
            self._connection.tools = tools

    def _stdio_parameters(self) -> StdioServerParameters:
        config = self._config
        assert config is not None and config.command is not None
        return StdioServerParameters(
            command=config.command.strip(),
            args=config.args,
            # Not the orchestrator's whole environment, which holds its own
            # keys and other servers' tokens: only the few variables a
            # program needs to start, plus what the file gives this server.
            env={**get_default_environment(), **config.env},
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
                raise ToolConfigError(f"the environment variable {config.token_env} is not set")
            headers["Authorization"] = f"Bearer {token}"
        # This HTTP client is ours, so it is ours to close: the stack does
        # that when the connection ends.
        http_client = await stack.enter_async_context(create_mcp_http_client(headers=headers))
        # Results are passed to the LLM as text, so whether one matches the
        # schema its tool declared does not matter here.
        return Client(
            streamable_http_client(config.url.strip(), http_client=http_client),
            validate_tool_results=False,
        )

    async def _list_tools(self, client: Any) -> dict[str, Tool]:
        tools: dict[str, Tool] = {}
        cursor: str | None = None
        while True:
            page = await client.list_tools(cursor=cursor)
            for remote in page.tools:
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
                return tools

    async def call(self, tool: Tool, arguments: dict[str, Any]) -> tuple[bool, str]:
        """Runs a tool. Returns whether it worked, and its text."""
        connection = self._connection
        if connection is None:
            return False, f"the {self.name} tools are not available right now"
        try:
            async with asyncio.timeout(self._call_timeout):
                result = await connection.client.call_tool(tool.remote_name, arguments)
        except TimeoutError:
            return False, f"the tool did not answer within {self._call_timeout:g} seconds"
        except (ConnectionClosedError, SessionNotFoundError) as error:
            # The server has forgotten this session, or has gone.
            return self._lost(error)
        except MCPError as error:
            # The server answered, with a refusal. The connection is fine.
            return False, _one_line(error)
        except Exception as error:  # noqa: BLE001 - whatever a broken connection raises
            return self._lost(error)
        return not result.is_error, _result_text(result)

    def _lost(self, error: BaseException) -> tuple[bool, str]:
        """The connection broke during a call: drop it and connect again."""
        log.warning("tool server %s failed during a call: %s", self.name, _one_line(error))
        self._connection = None
        self._broken.set()
        return False, f"the {self.name} tools are not available right now"


def _renamed(tool: Tool, taken: dict[str, Tool]) -> Tool | None:
    """Two tools of one server can differ only in characters the API does not
    allow in a name. The later one gets a number on the end."""
    for number in range(2, 100):
        name = f"{tool.name}_{number}"
        if name not in taken:
            return dataclasses.replace(tool, name=name) if _NAME_OK.match(name) else None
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

    @classmethod
    def from_configs(
        cls,
        configs: dict[str, ServerConfig],
        *,
        call_timeout_seconds: float,
        connect_timeout_seconds: float,
        retry_seconds: float,
        max_result_chars: int,
    ) -> "Toolbox":
        servers = [
            ToolServer(
                name,
                config,
                call_timeout_seconds=call_timeout_seconds,
                connect_timeout_seconds=connect_timeout_seconds,
                retry_seconds=retry_seconds,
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

    def _find(self, name: str) -> tuple[ToolServer, Tool] | None:
        for server in self.servers:
            for tool in server.tools():
                if tool.name == name:
                    return server, tool
        return None

    def specs(self) -> list[dict[str, Any]]:
        return [tool.spec() for server in self.servers for tool in server.tools()]

    async def call(self, name: str, arguments: str, *, room: str | None) -> str:
        found = self._find(name)
        if found is None:
            return f"Error: there is no tool called {name[:80]!r}."
        server, tool = found
        try:
            parsed = json.loads(arguments, parse_constant=_not_json) if arguments.strip() else {}
            # An escaped half of a surrogate pair parses, but is not text.
            json.dumps(parsed, ensure_ascii=False).encode("utf-8")
        except (ValueError, RecursionError):
            return "Error: the arguments were not valid JSON."
        if not isinstance(parsed, dict):
            return "Error: the arguments must be a JSON object."

        # Whatever the LLM put there, the room comes from the request.
        parsed.pop(ROOM_ARGUMENT, None)
        if tool.takes_room:
            if room:
                parsed[ROOM_ARGUMENT] = room
            elif tool.room_required:
                return (
                    "Error: this needs a room, and the request did not say which room it came from."
                )

        worked, text = await server.call(tool, parsed)
        if not worked:
            text = f"Error: {text or 'the tool failed'}"
        return text[: self.max_result_chars] or "Done."


def _not_json(constant: str) -> Any:
    """NaN and Infinity are accepted by Python's parser but are not JSON."""
    raise ValueError(f"{constant} is not JSON")
