"""Tool calling with the real LLM and a real tool server. Opt in: pytest -m live

The model is the one in the environment or orchestrator/.env; the tool server
is the fake one from the tests, started over stdio. Skipped, with the reason,
when the LLM is not reachable.

These check what must be true whatever words the model picks: that something
only a tool could know or do shows up in the reply.
"""

import sys
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from jarvis_orchestrator.app import create_app
from tests.fake_tool_server import PASSWORD
from tests.fakes import serve
from tests.integration.test_live_llm import ask, settings  # noqa: F401 - settings is a fixture

pytestmark = pytest.mark.live

TOOL_SERVER = Path(__file__).parent.parent / "fake_tool_server.py"


@pytest.fixture(scope="module")
def jarvis(settings, tmp_path_factory) -> Iterator[httpx.Client]:  # noqa: F811
    config = tmp_path_factory.mktemp("tools") / "tools.toml"
    config.write_text(
        "[servers.home]\n"
        f'command = "{sys.executable}"\n'
        f'args = ["{TOOL_SERVER}"]\n'
        f'cwd = "{TOOL_SERVER.parent.parent}"\n'
    )
    with_tools = settings.model_copy(update={"tools_config": str(config)})
    with serve(create_app(with_tools)) as url, httpx.Client(base_url=url, timeout=120) as http:
        assert http.get("/healthz").json()["tool_servers"] == {"home": "connected"}
        http.post("/v1/converse", json={"text": "Hello."}).raise_for_status()
        yield http


def test_the_model_looks_something_up_with_a_tool(jarvis):
    answer = ask(jarvis, "What is today's password?")["reply"]
    assert PASSWORD in answer.lower(), answer


def test_the_model_acts_in_the_room_the_request_came_from(jarvis):
    done = ask(jarvis, "Turn on the lamp.", room="kitchen")["reply"]
    assert "on" in done.lower(), done
    # The fake server remembers each room's lamp, so asking again shows which
    # room the first request really reached.
    kitchen = ask(jarvis, "Is the lamp on or off?", room="kitchen")["reply"]
    bedroom = ask(jarvis, "Is the lamp on or off?", room="bedroom")["reply"]
    assert " on" in kitchen.lower() and " off" not in kitchen.lower(), kitchen
    assert " off" in bedroom.lower(), bedroom


def test_the_room_is_the_requests_even_when_the_words_name_another(jarvis):
    ask(jarvis, "Turn on the lamp in the attic.", room="cellar")
    cellar = ask(jarvis, "Is the lamp on or off?", room="cellar")["reply"]
    attic = ask(jarvis, "Is the lamp on or off?", room="attic")["reply"]
    assert " on" in cellar.lower(), cellar
    assert " off" in attic.lower(), attic


def test_a_failed_tool_is_explained_aloud(jarvis):
    answer = ask(jarvis, "Open the garage door.")["reply"].lower()
    assert "jam" in answer, answer
    assert "is now open" not in answer and "is open" not in answer, answer


def test_a_plain_question_is_still_just_answered(jarvis):
    answer = ask(jarvis, "What is the capital of France?")["reply"]
    assert "paris" in answer.lower()
    assert PASSWORD not in answer.lower()


def test_tool_replies_are_still_written_for_the_ear(jarvis):
    answer = ask(jarvis, "What is today's password?")["reply"]
    assert "\n" not in answer and "*" not in answer and "`" not in answer, answer
    assert "__" not in answer and "{" not in answer, answer
    assert len(answer) < 300, answer
