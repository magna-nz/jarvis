"""The LLM, behind the OpenAI-compatible chat completions API.

Nothing here may depend on Ollama: any server that speaks
POST {base_url}/chat/completions must work (SPEC.md, section 5.2).
"""

import asyncio
import json
from typing import Protocol

import httpx

# One chat message, as the API takes it: {"role": ..., "content": ...}.
Message = dict[str, str]

# The most an answer may be, as sent. A spoken reply is a few hundred bytes;
# this only stops a broken server from filling memory.
MAX_RESPONSE_BYTES = 1_000_000


class LLMError(Exception):
    """The LLM could not produce a reply. The message is safe to log."""


class LLMUnavailable(LLMError):
    """The LLM could not be reached, or did not answer in time."""


class LLM(Protocol):
    async def complete(self, messages: list[Message]) -> str:
        """Returns the assistant's reply to the conversation so far."""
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

    async def complete(self, messages: list[Message]) -> str:
        body: dict[str, object] = {"model": self.model, "messages": messages, "stream": False}
        if self.reasoning_effort:
            body["reasoning_effort"] = self.reasoning_effort
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._timeout_seconds
        try:
            # httpx's own timeout is per read, so a server that drips bytes
            # would never trip it. This one covers the whole answer.
            async with asyncio.timeout_at(deadline):
                status, raw = await self._post(body, deadline)
        except (TimeoutError, httpx.TimeoutException) as error:
            raise self._too_slow() from error
        except (httpx.HTTPError, OSError) as error:
            # Closing a connection can itself fail, and that failure arrives
            # in place of whatever ended the call. Say what really happened.
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise asyncio.CancelledError from error
            if loop.time() >= deadline:
                raise self._too_slow() from error
            raise LLMUnavailable(f"the LLM could not be reached: {error}") from error

        if status != 200:
            detail = " ".join(raw[:400].decode("utf-8", "replace").split())[:200]
            raise LLMError(f"the LLM answered HTTP {status}: {detail}")
        try:
            content = json.loads(raw)["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError, RecursionError) as error:
            raise LLMError("the LLM's answer was not a chat completion") from error
        if not isinstance(content, str) or not content.strip():
            raise LLMError("the LLM's answer had no text")
        try:
            content.encode("utf-8")
        except UnicodeEncodeError as error:
            # A lone surrogate: it could be neither sent back to the caller
            # nor sent to the LLM again as history.
            raise LLMError("the LLM's answer was not valid text") from error
        return content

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
