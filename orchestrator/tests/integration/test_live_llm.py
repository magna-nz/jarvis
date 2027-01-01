"""The whole service against the real LLM. Opt in with: pytest -m live

Uses the LLM named in the environment or orchestrator/.env, which by default
is qwen3:8b on a local Ollama. Skipped, with the reason, when that LLM is not
reachable or does not have the model, so a machine without Ollama reports a
skip rather than a failure.

A real model's wording varies, so these check for what must be true of any
good answer, not for exact text.
"""

import re
import time
from collections.abc import Iterator

import httpx
import pytest

from jarvis_orchestrator.app import create_app
from jarvis_orchestrator.config import Settings
from tests.fakes import serve

pytestmark = pytest.mark.live


@pytest.fixture(scope="module")
def settings(tmp_path_factory) -> Settings:
    settings = Settings()
    headers = {"Authorization": f"Bearer {settings.llm_api_key}"} if settings.llm_api_key else {}
    try:
        response = httpx.get(f"{settings.llm_base_url}/models", headers=headers, timeout=5)
    except httpx.HTTPError as error:
        pytest.skip(f"no LLM at {settings.llm_base_url}: {error}")
    # Listing models is optional in this API. Where a server does list them,
    # a missing model is worth a clear skip; otherwise the tests find out.
    if response.status_code == 200:
        try:
            models = [m["id"] for m in response.json()["data"]]
        except (KeyError, TypeError, ValueError):
            models = None
        if models is not None and settings.llm_model not in models:
            pytest.skip(f"the LLM at {settings.llm_base_url} does not have {settings.llm_model}")
    # Never the tools.toml in this directory: once setup has run, that one
    # reaches the real Home Assistant, and a test must not switch real lights.
    no_tools = tmp_path_factory.mktemp("no-tools") / "tools.toml"
    no_tools.write_text("")
    # Nor the real reminders, and nothing a test does may reach a real room.
    reminders = tmp_path_factory.mktemp("reminders") / "reminders.db"
    return settings.model_copy(
        update={"tools_config": str(no_tools), "reminders_file": str(reminders), "ha_url": ""}
    )


@pytest.fixture(scope="module")
def jarvis(settings) -> Iterator[httpx.Client]:
    assert settings.tools_config, "a live test must never find the real tools.toml"
    with serve(create_app(settings)) as url, httpx.Client(base_url=url, timeout=120) as http:
        # The first request loads the model into memory, which can take a while.
        http.post("/v1/converse", json={"text": "Hello."}).raise_for_status()
        yield http


def ask(jarvis: httpx.Client, text: str, **fields) -> dict:
    response = jarvis.post("/v1/converse", json={"text": text, **fields})
    assert response.status_code == 200, response.text
    return response.json()


def test_a_plain_question_gets_the_right_answer(jarvis):
    answer = ask(jarvis, "What is the capital of France?")
    assert "paris" in answer["reply"].lower()
    assert answer["continue_listening"] is False


def test_a_follow_up_uses_the_conversation(jarvis):
    first = ask(jarvis, "My sister's name is Philippa. Please remember that.")
    second = ask(jarvis, "What is my sister's name?", session_id=first["session_id"])
    assert "philippa" in second["reply"].lower()


def test_a_new_session_does_not_know_the_old_one(jarvis):
    ask(jarvis, "The secret word is marmalade. Remember it.", session_id="live-a")
    other = ask(jarvis, "What is the secret word I told you?", session_id="live-b")
    assert "marmalade" not in other["reply"].lower()


def test_replies_are_written_for_the_ear(jarvis):
    answer = ask(jarvis, "What are the planets of the solar system?")["reply"]
    assert not re.search(r"(^|\s)([-*•]|\d+\.)\s", answer), f"looks like a list: {answer!r}"
    assert not re.search(r"[*_#`]{1,}", answer), f"has markup: {answer!r}"
    assert "<think>" not in answer.lower()
    assert "\n" not in answer
    assert len(answer) < 600, f"too long to say: {answer!r}"


def test_the_room_and_the_day_are_known(jarvis):
    where = ask(jarvis, "Which room am I in?", room="kitchen")["reply"]
    assert "kitchen" in where.lower()
    # The weekday, because a model says it one way; a year can be spoken as
    # "twenty twenty-seven" or "two thousand and twenty-seven".
    today = ask(jarvis, "What day of the week is it today?")["reply"]
    assert time.strftime("%A").lower() in today.lower()


def test_an_answer_comes_back_quickly_once_the_model_is_loaded(jarvis):
    started = time.monotonic()
    ask(jarvis, "What is two plus two?")
    took = time.monotonic() - started
    # Generous: this guards against thinking being left on (five seconds and
    # up), not against a slow machine.
    assert took < 4.0, f"took {took:.1f}s"
