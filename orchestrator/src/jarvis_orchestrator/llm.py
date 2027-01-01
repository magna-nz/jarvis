"""The LLM, behind the OpenAI-compatible chat completions API.

Nothing here may depend on Ollama: any server that speaks
POST {base_url}/chat/completions must work (SPEC.md, section 5.2).
"""

from typing import Protocol

import httpx

# One chat message, as the API takes it: {"role": ..., "content": ...}.
Message = dict[str, str]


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
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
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
        try:
            response = await self._client.post("chat/completions", json=body)
        except httpx.TimeoutException as error:
            raise LLMUnavailable(
                f"the LLM did not answer in time ({type(error).__name__})"
            ) from error
        except httpx.HTTPError as error:
            raise LLMUnavailable(f"the LLM could not be reached: {error}") from error

        if response.status_code != 200:
            detail = response.text.strip().replace("\n", " ")[:200]
            raise LLMError(f"the LLM answered HTTP {response.status_code}: {detail}")
        try:
            content = response.json()["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as error:
            raise LLMError("the LLM's answer was not a chat completion") from error
        if not isinstance(content, str) or not content.strip():
            raise LLMError("the LLM's answer had no text")
        return content
