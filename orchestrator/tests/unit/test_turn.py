import asyncio
from datetime import datetime

import pytest

from jarvis_orchestrator.llm import LLMError, LLMUnavailable
from jarvis_orchestrator.sessions import SessionStore
from jarvis_orchestrator.turn import Orchestrator, clean_reply
from tests.fakes import FakeLLM

NOW = datetime(2027, 1, 4, 7, 5)


def orchestrator(llm: FakeLLM, **session_options) -> Orchestrator:
    options = {"idle_seconds": 300, "max_exchanges": 10, "max_count": 100} | session_options
    return Orchestrator(llm, SessionStore(**options), now=lambda: NOW)


async def test_a_question_gets_the_llms_reply():
    llm = FakeLLM("Paris.")
    result = await orchestrator(llm).converse("What is the capital of France?")
    assert result.reply == "Paris."
    assert result.session_id
    assert result.continue_listening is False


async def test_the_llm_is_sent_the_system_prompt_then_the_question():
    llm = FakeLLM("Paris.")
    await orchestrator(llm).converse("What is the capital of France?", room="kitchen")
    (messages,) = llm.calls
    assert [m["role"] for m in messages] == ["system", "user"]
    assert "spoken aloud" in messages[0]["content"]
    assert "from the kitchen" in messages[0]["content"]
    assert "Monday 4 January 2027" in messages[0]["content"]
    assert messages[1]["content"] == "What is the capital of France?"


async def test_a_follow_up_in_the_same_session_carries_the_history():
    llm = FakeLLM("Paris.", "About two million.")
    jarvis = orchestrator(llm)
    first = await jarvis.converse("What is the capital of France?")
    second = await jarvis.converse("How many people live there?", session_id=first.session_id)
    assert second.session_id == first.session_id
    assert [(m["role"], m["content"]) for m in llm.calls[1][1:]] == [
        ("user", "What is the capital of France?"),
        ("assistant", "Paris."),
        ("user", "How many people live there?"),
    ]


async def test_different_sessions_do_not_share_history():
    llm = FakeLLM("one", "two")
    jarvis = orchestrator(llm)
    await jarvis.converse("first", session_id="a")
    await jarvis.converse("second", session_id="b")
    assert [m["role"] for m in llm.calls[1]] == ["system", "user"]


async def test_the_system_prompt_is_rebuilt_each_turn_not_stored_in_history():
    llm = FakeLLM("one", "two")
    jarvis = orchestrator(llm)
    await jarvis.converse("first", session_id="a", room="kitchen")
    await jarvis.converse("second", session_id="a", room="bedroom")
    second = llm.calls[1]
    assert [m["role"] for m in second].count("system") == 1
    assert "from the bedroom" in second[0]["content"]


async def test_only_recent_exchanges_are_sent():
    llm = FakeLLM()
    jarvis = orchestrator(llm, max_exchanges=2)
    for n in range(1, 5):
        await jarvis.converse(f"q{n}", session_id="a")
    assert [m["content"] for m in llm.calls[3][1:]] == [
        "q2", "You said: q2", "q3", "You said: q3", "q4",
    ]  # fmt: skip


@pytest.mark.parametrize("error", [LLMError("boom"), LLMUnavailable("down")])
async def test_a_failed_turn_raises_and_leaves_the_history_alone(error):
    llm = FakeLLM("Paris.", error, "Still Paris.")
    jarvis = orchestrator(llm)
    await jarvis.converse("capital of France?", session_id="a")
    with pytest.raises(type(error)):
        await jarvis.converse("and again?", session_id="a")
    await jarvis.converse("once more?", session_id="a")
    assert [m["content"] for m in llm.calls[2][1:]] == [
        "capital of France?", "Paris.", "once more?",
    ]  # fmt: skip


async def test_two_requests_in_one_session_run_one_after_the_other():
    llm = FakeLLM("first reply", "second reply")
    llm.gate = asyncio.Event()
    jarvis = orchestrator(llm)
    first = asyncio.create_task(jarvis.converse("one", session_id="a"))
    second = asyncio.create_task(jarvis.converse("two", session_id="a"))
    await asyncio.sleep(0.01)
    assert len(llm.calls) == 1  # the second is waiting for the first
    llm.gate.set()
    await asyncio.gather(first, second)
    assert [m["content"] for m in llm.calls[1][1:]] == ["one", "first reply", "two"]


async def test_requests_in_different_sessions_run_at_the_same_time():
    llm = FakeLLM("a reply", "b reply")
    llm.gate = asyncio.Event()
    jarvis = orchestrator(llm)
    tasks = [
        asyncio.create_task(jarvis.converse("one", session_id="a")),
        asyncio.create_task(jarvis.converse("two", session_id="b")),
    ]
    await asyncio.sleep(0.01)
    assert len(llm.calls) == 2
    llm.gate.set()
    await asyncio.gather(*tasks)


async def test_reasoning_is_never_spoken_or_remembered():
    llm = FakeLLM("<think>The user wants a capital.\nEasy.</think>\n\nParis.", "ok")
    jarvis = orchestrator(llm)
    result = await jarvis.converse("capital of France?", session_id="a")
    assert result.reply == "Paris."
    await jarvis.converse("thanks", session_id="a")
    assert llm.calls[1][2] == {"role": "assistant", "content": "Paris."}


async def test_a_reply_that_is_only_reasoning_is_a_failure():
    llm = FakeLLM("<think>hmm</think>")
    with pytest.raises(LLMError, match="nothing to say"):
        await orchestrator(llm).converse("hello")


@pytest.mark.parametrize(
    ("raw", "spoken"),
    [
        ("Paris.", "Paris."),
        ("  Paris.\n", "Paris."),
        (
            "Showers in the morning,\nclearing by lunch.",
            "Showers in the morning, clearing by lunch.",
        ),
        ("<think>a</think>One.<THINK>b</THINK> Two.", "One. Two."),
        ("Paris. <think>cut off before it clo", "Paris."),
        ("<think>never closed", ""),
    ],
)
def test_clean_reply(raw, spoken):
    assert clean_reply(raw) == spoken
