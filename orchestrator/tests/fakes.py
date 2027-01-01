"""Stand-ins for the LLM, shared by the unit and integration tests."""

import asyncio
import contextlib
import socket
import threading
import time
from collections.abc import Iterator

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from jarvis_orchestrator.llm import LLMError, LLMReply, Message, ToolCall


class FakeLLM:
    """An LLM that answers from a script and remembers what it was asked.

    Each entry in `replies` is the answer to one call: a string, a list of
    tool calls as (name, arguments) pairs, or an exception to raise. When the
    script runs out, it echoes the question.
    """

    def __init__(self, *replies: str | list | Exception) -> None:
        self.replies = list(replies)
        self.calls: list[list[Message]] = []
        # The tools offered on each call; None when none were.
        self.offered: list[list[dict] | None] = []
        # Set to hold every call until released, to test overlapping turns.
        self.gate: asyncio.Event | None = None

    async def complete(self, messages: list[Message], tools: list[dict] | None = None) -> LLMReply:
        self.calls.append([dict(m) for m in messages])
        self.offered.append(tools)
        if self.gate is not None:
            await self.gate.wait()
        if not self.replies:
            return LLMReply(content=f"You said: {messages[-1]['content']}")
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, list):
            return LLMReply(
                tool_calls=[
                    ToolCall(id=f"call_{n}", name=name, arguments=arguments)
                    for n, (name, arguments) in enumerate(reply)
                ]
            )
        return LLMReply(content=reply)


def completion(content: object) -> dict:
    """A chat completion body, as an OpenAI-compatible server returns it."""
    return {
        "id": "chatcmpl-fake",
        "object": "chat.completion",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
    }


def _scripted(entry: dict) -> dict:
    message: dict = {"role": "assistant", "content": entry.get("content", "")}
    if "tool_calls" in entry:
        message["tool_calls"] = [
            {"id": f"call_{n}", "type": "function", "function": {"name": name, "arguments": args}}
            for n, (name, args) in enumerate(entry["tool_calls"])
        ]
    return {"choices": [{"index": 0, "message": message, "finish_reason": "stop"}]}


class FakeTools:
    """Tools that answer from a table and remember how they were called."""

    def __init__(self, **results: str) -> None:
        self.results = results
        self.calls: list[tuple[str, str, str | None]] = []

    def specs(self) -> list[dict]:
        return [
            {"type": "function", "function": {"name": name, "description": "", "parameters": {}}}
            for name in self.results
        ]

    async def call(self, name: str, arguments: str, *, room: str | None) -> str:
        self.calls.append((name, arguments, room))
        return self.results.get(name, f"Error: there is no tool called {name!r}.")


class FakeLLMServer:
    """A real HTTP server speaking just enough of the OpenAI chat API.

    `behaviour` decides the next answer: "ok", "error" (HTTP 500), "garbage"
    (not JSON), "empty" (no text) or "slow" (answers after `delay` seconds).
    """

    def __init__(self) -> None:
        self.behaviour = "ok"
        self.delay = 0.0
        self.requests: list[dict] = []
        # Messages to answer with, one per request, before the usual answer:
        # {"content": ...} or {"tool_calls": [(name, arguments), ...]}.
        self.script: list[dict] = []
        self.auth_headers: list[str | None] = []
        self.app = FastAPI()
        self.app.post("/v1/chat/completions")(self._chat)

    async def _chat(self, request: Request):
        body = await request.json()
        self.requests.append(body)
        self.auth_headers.append(request.headers.get("authorization"))
        if self.behaviour == "error":
            return PlainTextResponse("model exploded", status_code=500)
        if self.behaviour == "garbage":
            return PlainTextResponse("<html>not json</html>")
        if self.behaviour == "empty":
            return JSONResponse(completion("   "))
        if self.behaviour == "slow":
            await asyncio.sleep(self.delay)
        if self.script:
            return JSONResponse(_scripted(self.script.pop(0)))
        said = body["messages"][-1]["content"]
        turns = sum(1 for m in body["messages"] if m["role"] == "user")
        return JSONResponse(completion(f"Answer {turns} to: {said}"))


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextlib.contextmanager
def serve(app: FastAPI) -> Iterator[str]:
    """Runs an app on a real socket in a background thread; yields its URL."""
    # Port 0: the system picks a free one, so nothing can take it in between.
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="on")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if time.monotonic() > deadline or not thread.is_alive():
            raise RuntimeError("the test server did not start")
        time.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


__all__ = ["FakeLLM", "FakeLLMServer", "LLMError", "completion", "free_port", "serve"]
