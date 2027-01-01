import json

import httpx
import pytest

from jarvis_orchestrator.llm import LLMError, LLMUnavailable, OpenAICompatibleLLM
from tests.fakes import completion

MESSAGES = [{"role": "user", "content": "hello"}]


def client(handler, **options) -> OpenAICompatibleLLM:
    return OpenAICompatibleLLM(
        "http://llm.test/v1", "test-model", transport=httpx.MockTransport(handler), **options
    )


async def test_it_posts_a_chat_completion_and_returns_the_text():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json=completion("Hi there."))

    assert await client(handler).complete(MESSAGES) == "Hi there."
    assert seen["url"] == "http://llm.test/v1/chat/completions"
    assert seen["body"] == {"model": "test-model", "messages": MESSAGES, "stream": False}
    assert seen["auth"] is None


async def test_a_base_url_with_a_trailing_slash_gives_the_same_address():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(200, json=completion("ok"))

    llm = OpenAICompatibleLLM("http://llm.test/v1/", "m", transport=httpx.MockTransport(handler))
    await llm.complete(MESSAGES)
    assert seen["url"] == "http://llm.test/v1/chat/completions"


async def test_reasoning_effort_is_sent_when_set_and_left_out_when_empty():
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json=completion("ok"))

    await client(handler, reasoning_effort="none").complete(MESSAGES)
    await client(handler, reasoning_effort="").complete(MESSAGES)
    assert bodies[0]["reasoning_effort"] == "none"
    assert "reasoning_effort" not in bodies[1]


async def test_the_api_key_is_sent_as_a_bearer_token():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json=completion("ok"))

    await client(handler, api_key="sk-test").complete(MESSAGES)
    assert seen["auth"] == "Bearer sk-test"


async def test_an_error_status_is_a_failure_that_names_the_status():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="model exploded\nbadly")

    with pytest.raises(LLMError, match="HTTP 500: model exploded badly") as caught:
        await client(handler).complete(MESSAGES)
    assert not isinstance(caught.value, LLMUnavailable)


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, text="<html>not json</html>"),
        httpx.Response(200, json={"choices": []}),
        httpx.Response(200, json={"unexpected": True}),
        httpx.Response(200, json=[1, 2, 3]),
        httpx.Response(200, json={"choices": [{"message": {}}]}),
    ],
)
async def test_an_answer_that_is_not_a_chat_completion_is_a_failure(response):
    with pytest.raises(LLMError, match="not a chat completion"):
        await client(lambda request: response).complete(MESSAGES)


@pytest.mark.parametrize("content", ["", "   \n", None, 42])
async def test_an_answer_with_no_text_is_a_failure(content):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=completion(content))

    with pytest.raises(LLMError, match="no text"):
        await client(handler).complete(MESSAGES)


async def test_a_refused_connection_means_the_llm_is_unavailable():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    with pytest.raises(LLMUnavailable, match="could not be reached"):
        await client(handler).complete(MESSAGES)


async def test_a_timeout_means_the_llm_is_unavailable():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("too slow")

    with pytest.raises(LLMUnavailable, match="did not answer in time"):
        await client(handler).complete(MESSAGES)
