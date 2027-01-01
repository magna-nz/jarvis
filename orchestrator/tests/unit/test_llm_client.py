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

    assert (await client(handler).complete(MESSAGES)).content == "Hi there."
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

    with pytest.raises(LLMError, match="HTTP 500$") as caught:
        await client(handler).complete(MESSAGES)
    # What the server said is kept apart from the message, which gets logged.
    assert caught.value.detail == "model exploded badly"
    assert not isinstance(caught.value, LLMUnavailable)


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, text="<html>not json</html>"),
        httpx.Response(200, json={"choices": []}),
        httpx.Response(200, json={"unexpected": True}),
        httpx.Response(200, json=[1, 2, 3]),
        httpx.Response(200, json={"choices": [{"message": "hello"}]}),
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

    with pytest.raises(LLMUnavailable, match="did not answer within"):
        await client(handler).complete(MESSAGES)


# --- tool calls

TOOLS = [{"type": "function", "function": {"name": "lamp", "description": "", "parameters": {}}}]


def tool_reply(*calls: dict, content=None) -> dict:
    return {
        "choices": [
            {"message": {"role": "assistant", "content": content, "tool_calls": list(calls)}}
        ]
    }


def call(name="lamp", arguments='{"state": "on"}', **extra) -> dict:
    return {
        "id": "abc",
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    } | extra


async def test_tools_are_sent_when_offered_and_left_out_when_not():
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json=completion("ok"))

    await client(handler).complete(MESSAGES, TOOLS)
    await client(handler).complete(MESSAGES)
    await client(handler).complete(MESSAGES, [])
    assert bodies[0]["tools"] == TOOLS
    assert "tools" not in bodies[1] and "tools" not in bodies[2]


async def test_a_tool_call_is_read_and_needs_no_text():
    reply = await client(lambda r: httpx.Response(200, json=tool_reply(call()))).complete(
        MESSAGES, TOOLS
    )
    assert reply.content == ""
    assert [(c.id, c.name, c.arguments) for c in reply.tool_calls] == [
        ("abc", "lamp", '{"state": "on"}')
    ]
    assert reply.as_message() == {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "abc",
                "type": "function",
                "function": {"name": "lamp", "arguments": '{"state": "on"}'},
            }
        ],
    }


async def test_arguments_sent_as_an_object_and_a_missing_id_are_accepted():
    raw = {"function": {"name": "lamp", "arguments": {"state": "on"}}}
    reply = await client(lambda r: httpx.Response(200, json=tool_reply(raw, raw))).complete(
        MESSAGES, TOOLS
    )
    assert [c.arguments for c in reply.tool_calls] == ['{"state": "on"}'] * 2
    first, second = (c.id for c in reply.tool_calls)
    assert first and second and first != second


async def test_an_empty_tool_call_list_is_an_ordinary_answer():
    body = {"choices": [{"message": {"content": "Paris.", "tool_calls": []}}]}
    reply = await client(lambda r: httpx.Response(200, json=body)).complete(MESSAGES, TOOLS)
    assert reply.content == "Paris." and reply.tool_calls == []


@pytest.mark.parametrize(
    "calls",
    [
        "lamp",
        [{"function": {"name": ""}}],
        [{"function": {"arguments": "{}"}}],
        [{"function": "lamp"}],
        ["lamp"],
        [call()] * 21,
    ],
)
async def test_malformed_tool_calls_are_a_failure(calls):
    body = {"choices": [{"message": {"content": None, "tool_calls": calls}}]}
    with pytest.raises(LLMError, match="tool calls were not usable"):
        await client(lambda r: httpx.Response(200, json=body)).complete(MESSAGES, TOOLS)


async def test_a_tool_call_when_none_was_offered_is_a_failure():
    with pytest.raises(LLMError, match="none was offered"):
        await client(lambda r: httpx.Response(200, json=tool_reply(call()))).complete(MESSAGES)


async def test_broken_unicode_in_a_tool_call_is_a_failure():
    function = b'{"name":"lamp","arguments":"\\ud800"}'
    raw = b'{"choices":[{"message":{"tool_calls":[{"id":"a","function":' + function + b"}]}}]}"
    with pytest.raises(LLMError, match="not valid text"):
        await client(lambda r: httpx.Response(200, content=raw)).complete(MESSAGES, TOOLS)
