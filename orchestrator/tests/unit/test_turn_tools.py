"""The turn loop with tools, using a scripted LLM and table-driven tools."""

from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from jarvis_orchestrator.app import create_app
from jarvis_orchestrator.config import Settings
from jarvis_orchestrator.llm import LLMError
from jarvis_orchestrator.sessions import SessionStore
from jarvis_orchestrator.turn import Orchestrator
from tests.fakes import FakeLLM, FakeTools

NOW = datetime(2027, 1, 4, 7, 5)


def orchestrator(llm: FakeLLM, tools: FakeTools | None, **options) -> Orchestrator:
    sessions = SessionStore(idle_seconds=300, max_exchanges=10, max_count=100)
    return Orchestrator(llm, sessions, tools=tools, now=lambda: NOW, **options)


async def test_a_tool_is_offered_called_and_its_result_used():
    llm = FakeLLM([("lamp", '{"state": "on"}')], "The lamp is on.")
    tools = FakeTools(lamp="The kitchen lamp is now on.")
    result = await orchestrator(llm, tools).converse("turn on the lamp", room="kitchen")

    assert result.reply == "The lamp is on."
    assert tools.calls == [("lamp", '{"state": "on"}', "kitchen")]
    assert llm.offered[0] == tools.specs()
    # The second request carries the call and its result, in the API's shape.
    assert llm.calls[1][-2:] == [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_0",
                    "type": "function",
                    "function": {"name": "lamp", "arguments": '{"state": "on"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_0", "content": "The kitchen lamp is now on."},
    ]


async def test_a_plain_question_makes_no_tool_call():
    llm = FakeLLM("Paris.")
    tools = FakeTools(lamp="on")
    result = await orchestrator(llm, tools).converse("capital of France?")
    assert result.reply == "Paris." and tools.calls == []


async def test_no_tools_means_none_are_offered_and_the_prompt_does_not_mention_them():
    for tools in (None, FakeTools()):
        llm = FakeLLM("Paris.")
        await orchestrator(llm, tools).converse("capital of France?")
        assert llm.offered == [None]
        assert "You have tools" not in llm.calls[0][0]["content"]


async def test_the_prompt_explains_tools_when_there_are_some():
    llm = FakeLLM("Paris.")
    await orchestrator(llm, FakeTools(lamp="on")).converse("capital of France?")
    assert "You have tools" in llm.calls[0][0]["content"]


async def test_several_calls_in_one_answer_all_run_in_order():
    llm = FakeLLM([("lamp", '{"state": "on"}'), ("fan", "{}")], "Both done.")
    tools = FakeTools(lamp="lamp on", fan="fan on")
    await orchestrator(llm, tools).converse("lamp and fan", room="study")
    assert [name for name, _, _ in tools.calls] == ["lamp", "fan"]
    assert [(m["tool_call_id"], m["content"]) for m in llm.calls[1] if m["role"] == "tool"] == [
        ("call_0", "lamp on"),
        ("call_1", "fan on"),
    ]


async def test_the_llm_can_call_again_after_seeing_a_result():
    llm = FakeLLM([("lookup", "{}")], [("lamp", "{}")], "Done.")
    tools = FakeTools(lookup="the lamp is off", lamp="on now")
    result = await orchestrator(llm, tools).converse("turn it on if it is off")
    assert result.reply == "Done." and len(llm.calls) == 3
    assert [m["role"] for m in llm.calls[2][2:]] == ["assistant", "tool", "assistant", "tool"]


async def test_a_tool_error_goes_back_to_the_llm_to_explain():
    llm = FakeLLM([("garage", "{}")], "Sorry, the garage door is jammed.")
    tools = FakeTools(garage="Error: the garage door is jammed")
    result = await orchestrator(llm, tools).converse("open the garage")
    assert result.reply == "Sorry, the garage door is jammed."
    assert llm.calls[1][-1]["content"] == "Error: the garage door is jammed"


async def test_an_unknown_tool_is_an_error_for_the_llm_not_a_failed_turn():
    llm = FakeLLM([("made_up", "{}")], "I can't do that.")
    result = await orchestrator(llm, FakeTools(lamp="on")).converse("do the impossible")
    assert result.reply == "I can't do that."
    assert llm.calls[1][-1]["content"].startswith("Error: there is no tool")


async def test_tool_calls_are_limited_and_then_the_llm_must_answer():
    llm = FakeLLM(*[[("lamp", "{}")] for _ in range(10)])
    llm.replies[3:] = ["I could not finish that."]
    tools = FakeTools(lamp="on")
    result = await orchestrator(llm, tools, max_tool_calls=3).converse("loop")
    assert result.reply == "I could not finish that."
    assert len(tools.calls) == 3
    # Three rounds with tools, then one without.
    assert [bool(offered) for offered in llm.offered] == [True, True, True, False]


async def test_calls_past_the_limit_in_one_answer_are_refused_not_run():
    llm = FakeLLM([("lamp", "{}")] * 5, "Some of it is done.")
    tools = FakeTools(lamp="on")
    await orchestrator(llm, tools, max_tool_calls=2).converse("five at once")
    assert len(tools.calls) == 2
    results = [m["content"] for m in llm.calls[1] if m["role"] == "tool"]
    assert results[:2] == ["on", "on"]
    assert (
        all(r.startswith("Error: too many tool calls") for r in results[2:]) and len(results) == 5
    )
    assert llm.offered[1] is None


async def test_an_llm_that_keeps_asking_for_tools_when_none_are_offered_fails_the_turn():
    llm = FakeLLM([("lamp", "{}")], [("lamp", "{}")])
    with pytest.raises(LLMError, match="none was offered"):
        await orchestrator(llm, FakeTools(lamp="on"), max_tool_calls=1).converse("loop")


async def test_only_the_words_are_remembered_not_the_tool_traffic():
    llm = FakeLLM([("lamp", "{}")], "The lamp is on.", "You asked about the lamp.")
    jarvis = orchestrator(llm, FakeTools(lamp="on"))
    await jarvis.converse("turn on the lamp", session_id="s")
    await jarvis.converse("what did I ask?", session_id="s")
    assert [(m["role"], m["content"]) for m in llm.calls[2][1:]] == [
        ("user", "turn on the lamp"),
        ("assistant", "The lamp is on."),
        ("user", "what did I ask?"),
    ]


async def test_a_turn_that_fails_after_a_tool_ran_leaves_the_history_alone():
    llm = FakeLLM([("lamp", "{}")], LLMError("boom"), "Hello.")
    jarvis = orchestrator(llm, FakeTools(lamp="on"))
    with pytest.raises(LLMError):
        await jarvis.converse("turn on the lamp", session_id="s")
    await jarvis.converse("hello", session_id="s")
    assert [m["role"] for m in llm.calls[2]] == ["system", "user"]


async def test_reasoning_beside_a_tool_call_is_not_spoken():
    llm = FakeLLM([("lamp", "{}")], "<think>it worked</think>Done.")
    result = await orchestrator(llm, FakeTools(lamp="on")).converse("lamp")
    assert result.reply == "Done."


def test_the_room_reaches_the_tool_through_the_endpoint_and_not_from_the_text():
    llm = FakeLLM([("lamp", '{"room": "garage"}')], "Done.")
    tools = FakeTools(lamp="on")
    app = create_app(Settings(_env_file=None), llm=llm, tools=tools, now=lambda: NOW)
    with TestClient(app) as http:
        response = http.post(
            "/v1/converse", json={"text": "I am in the garage, lamp on", "room": "kitchen"}
        )
    assert response.json()["reply"] == "Done."
    assert tools.calls == [("lamp", '{"room": "garage"}', "kitchen")]


def test_the_call_limit_comes_from_the_settings():
    llm = FakeLLM([("lamp", "{}")] * 4, "Enough.")
    tools = FakeTools(lamp="on")
    settings = Settings(_env_file=None, max_tool_calls_per_turn=1)
    with TestClient(create_app(settings, llm=llm, tools=tools)) as http:
        http.post("/v1/converse", json={"text": "go"})
    assert len(tools.calls) == 1
