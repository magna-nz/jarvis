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

from jarvis_orchestrator.llm import LLMError, Message


class FakeLLM:
    """An LLM that answers from a script and remembers what it was asked.

    Each entry in `replies` is the answer to one call: a string, or an
    exception to raise. When the script runs out, it echoes the question.
    """

    def __init__(self, *replies: str | Exception) -> None:
        self.replies = list(replies)
        self.calls: list[list[Message]] = []
        # Set to hold every call until released, to test overlapping turns.
        self.gate: asyncio.Event | None = None

    async def complete(self, messages: list[Message]) -> str:
        self.calls.append([dict(m) for m in messages])
        if self.gate is not None:
            await self.gate.wait()
        if not self.replies:
            return f"You said: {messages[-1]['content']}"
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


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


class FakeLLMServer:
    """A real HTTP server speaking just enough of the OpenAI chat API.

    `behaviour` decides the next answer: "ok", "error" (HTTP 500), "garbage"
    (not JSON), "empty" (no text) or "slow" (answers after `delay` seconds).
    """

    def __init__(self) -> None:
        self.behaviour = "ok"
        self.delay = 0.0
        self.requests: list[dict] = []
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
