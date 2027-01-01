"""The LLM, behind the OpenAI-compatible chat completions API.

Nothing here may depend on Ollama: any server that speaks
POST {base_url}/chat/completions must work (SPEC.md, section 5.2).
"""

import asyncio
import json
import uuid
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

# One chat message, as the API takes it: {"role": ..., "content": ...}, plus
# "tool_calls" on an assistant message and "tool_call_id" on a tool's result.
Message = dict[str, Any]

# More tool calls than this in one answer means the model has gone wrong.
MAX_TOOL_CALLS_PER_REPLY = 20

# The most an answer may be, as sent. A spoken reply is a few hundred bytes;
# this only stops a broken server from filling memory.
MAX_RESPONSE_BYTES = 1_000_000


class LLMError(Exception):
    """The LLM could not produce a reply. The message is safe to log.

    `detail` is what the LLM server itself said, if anything. It is not safe
    to log: a server's error can quote the request back, words and all.
    """

    def __init__(self, message: str, *, detail: str = "") -> None:
        super().__init__(message)
        self.detail = detail


class LLMUnavailable(LLMError):
    """The LLM could not be reached, or did not answer in time."""


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    # The arguments as the model wrote them: JSON text, not yet checked.
    arguments: str


@dataclass(frozen=True)
class LLMReply:
    """What the model answered: words, or tools it wants run first."""

    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)

    def as_message(self) -> Message:
        """The reply as an assistant message, to send back with tool results."""
        message: Message = {"role": "assistant", "content": self.content}
        if self.tool_calls:
            message["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {"name": call.name, "arguments": _replayable(call.arguments)},
                }
                for call in self.tool_calls
            ]
        return message


def _replayable(arguments: str) -> str:
    """Arguments as they can be sent back to the LLM.

    Some servers refuse a whole request whose history holds arguments that are
    not a JSON object. The tool result already says what was wrong with them,
    so what the LLM sent is replaced with an empty object.
    """
    try:
        parsed = json.loads(arguments, parse_constant=_refuse)
        json.dumps(parsed, allow_nan=False, ensure_ascii=False).encode("utf-8")
    except (ValueError, RecursionError):
        return "{}"
    return arguments if isinstance(parsed, dict) else "{}"


def _refuse(constant: str) -> Any:
    raise ValueError(constant)


class LLM(Protocol):
    async def complete(
        self, messages: list[Message], tools: list[dict[str, Any]] | None = None
    ) -> LLMReply:
        """Returns the assistant's reply to the conversation so far.

        With `tools`, the reply may be tool calls in place of words. Without,
        it is always words.
        """
        ...


class OpenAICompatibleLLM:
    def __init__(
        self,
        base_url: str,
        model: str,
        *,
        api_key: str = "",
        timeout_seconds: float = 60.0,
        reasoning_effort: str = "",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.model = model
        self.reasoning_effort = reasoning_effort
        self._timeout_seconds = timeout_seconds
        headers = {"Accept-Encoding": "identity"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/") + "/",
            headers=headers,
            timeout=timeout_seconds,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def complete(
        self, messages: list[Message], tools: list[dict[str, Any]] | None = None
    ) -> LLMReply:
        body: dict[str, object] = {"model": self.model, "messages": messages, "stream": False}
        if tools:
            body["tools"] = tools
        if self.reasoning_effort:
            body["reasoning_effort"] = self.reasoning_effort
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._timeout_seconds
        try:
            # httpx's own timeout is per read, so a server that drips bytes
            # would never trip it. This one covers the whole answer.
            async with asyncio.timeout_at(deadline):
                status, raw = await self._post(body, deadline)
        except (httpx.HTTPError, OSError) as error:
            # Closing a connection can itself fail, and that failure arrives
            # in place of whatever ended the call. Say what really happened.
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise asyncio.CancelledError from error
            timed_out = isinstance(error, TimeoutError | httpx.TimeoutException)
            if timed_out or loop.time() >= deadline:
                raise self._too_slow() from error
            # The kind of failure only. The text of some of these quotes what
            # the server sent, and a broken server can send the request back.
            raise LLMUnavailable(
                f"the LLM could not be reached ({type(error).__name__})", detail=str(error)[:200]
            ) from error

        if status != 200:
            detail = " ".join(raw[:400].decode("utf-8", "replace").split())[:200]
            raise LLMError(f"the LLM answered HTTP {status}", detail=detail)
        try:
            message = json.loads(raw)["choices"][0]["message"]
            content = message.get("content")
            raw_calls = message.get("tool_calls")
        except (
            ValueError,
            KeyError,
            IndexError,
            TypeError,
            AttributeError,
            RecursionError,
        ) as error:
            raise LLMError("the LLM's answer was not a chat completion") from error

        calls = _tool_calls(raw_calls)
        if calls and not tools:
            raise LLMError("the LLM asked for a tool when none was offered")
        if calls:
            # Words beside a tool call are the model thinking aloud.
            content = content if isinstance(content, str) else ""
        elif not isinstance(content, str) or not content.strip():
            raise LLMError("the LLM's answer had no text")
        try:
            content.encode("utf-8")
            for call in calls:
                f"{call.id}{call.name}{call.arguments}".encode()
        except UnicodeEncodeError as error:
            # A lone surrogate: it could be neither sent back to the caller
            # nor sent to the LLM again as history.
            raise LLMError("the LLM's answer was not valid text") from error
        return LLMReply(content=content, tool_calls=calls)

    def _too_slow(self) -> LLMUnavailable:
        return LLMUnavailable(f"the LLM did not answer within {self._timeout_seconds:g} seconds")

    async def _post(self, body: dict[str, object], deadline: float) -> tuple[int, bytes]:
        loop = asyncio.get_running_loop()
        async with self._client.stream("POST", "chat/completions", json=body) as response:
            # A compressed answer is expanded before it can be measured, so a
            # few kilobytes could become gigabytes. None was asked for.
            if response.headers.get("content-encoding", "identity").lower() != "identity":
                raise LLMError("the LLM's answer was compressed, which was not asked for")
            chunks: list[bytes] = []
            size = 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > MAX_RESPONSE_BYTES:
                    raise LLMError(
                        f"the LLM's answer was too large (over {MAX_RESPONSE_BYTES} bytes)"
                    )
                # Bytes already waiting arrive without a pause, and a timer
                # only fires in a pause, so the clock is checked here too.
                if loop.time() >= deadline:
                    raise TimeoutError
                chunks.append(chunk)
            return response.status_code, b"".join(chunks)


def _tool_calls(raw: object) -> list[ToolCall]:
    """The tool calls in an answer, checked. Raises LLMError if malformed."""
    if raw is None or raw == []:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_TOOL_CALLS_PER_REPLY:
        raise LLMError("the LLM's tool calls were not usable")
    calls: list[ToolCall] = []
    seen: set[str] = set()
    for item in raw:
        function = item.get("function") if isinstance(item, dict) else None
        name = function.get("name") if isinstance(function, dict) else None
        if not isinstance(name, str) or not name:
            raise LLMError("the LLM's tool calls were not usable")
        arguments = function.get("arguments", "")
        if arguments is None:
            arguments = ""
        elif not isinstance(arguments, str):
            # Some servers send the arguments as an object, not as JSON text.
            try:
                arguments = json.dumps(arguments)
            except (TypeError, ValueError) as error:
                raise LLMError("the LLM's tool calls were not usable") from error
        call_id = item.get("id")
        if not isinstance(call_id, str) or not call_id or call_id in seen:
            # Missing, or the same as an earlier one: each result has to be
            # matched to exactly one call.
            call_id = f"call_{uuid.uuid4().hex[:12]}"
            while call_id in seen:
                call_id = f"call_{uuid.uuid4().hex[:12]}"
        seen.add(call_id)
        calls.append(ToolCall(id=call_id, name=name, arguments=arguments))
    return calls
