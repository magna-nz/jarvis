"""Reminders with the real LLM and the real reminders tool server.
Opt in: pytest -m live

These check what the reminder came out as: its words and its moment. The
model's own reply is only checked for saying a time.
"""

import sys
from collections.abc import Iterator
from datetime import datetime, timedelta

import httpx
import pytest
import uvicorn

from jarvis_orchestrator.app import create_app
from tests.fakes import free_port
from tests.integration.test_live_llm import ask, settings  # noqa: F401 - settings is a fixture

pytestmark = pytest.mark.live


@pytest.fixture(scope="module")
def service(settings, tmp_path_factory) -> Iterator[httpx.Client]:  # noqa: F811
    import threading
    import time

    # The tool server calls back to the orchestrator, so the port is chosen first.
    port = free_port()
    config = tmp_path_factory.mktemp("tools") / "tools.toml"
    config.write_text(
        "[servers.reminders]\n"
        f'command = "{sys.executable}"\n'
        'args = ["-m", "jarvis_orchestrator.reminder_tools"]\n'
        f'env = {{ JARVIS_URL = "http://127.0.0.1:{port}" }}\n'
    )
    with_tools = settings.model_copy(update={"tools_config": str(config)})
    server = uvicorn.Server(
        uvicorn.Config(create_app(with_tools), host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=120) as http:
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                try:
                    if http.get("/healthz").json()["tool_servers"] == {"reminders": "connected"}:
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(0.2)
            else:
                raise RuntimeError("the reminders tool server did not connect")
            http.post("/v1/converse", json={"text": "Hello."}).raise_for_status()
            yield http
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@pytest.fixture
def jarvis(service) -> httpx.Client:
    for reminder in waiting(service):
        service.delete(f"/v1/reminders/{reminder['id']}")
    return service


def waiting(http: httpx.Client) -> list[dict]:
    return http.get("/v1/reminders").json()["reminders"]


def due(reminder: dict) -> datetime:
    return datetime.fromisoformat(reminder["due"]).astimezone().replace(tzinfo=None)


def the_one(http: httpx.Client, reply: str) -> dict:
    reminders = waiting(http)
    assert len(reminders) == 1, (reply, reminders)
    return reminders[0]


def test_at_six_is_the_next_six_o_clock(jarvis):
    reply = ask(jarvis, "Remind me at six to ring Mum.", room="Kitchen")["reply"]
    made = the_one(jarvis, reply)
    assert "mum" in made["text"].lower(), made
    assert "remind" not in made["text"].lower() and "six" not in made["text"].lower(), made
    assert made["room"] == "Kitchen"
    ahead = due(made) - datetime.now()
    assert (due(made).hour % 12, due(made).minute) == (6, 0), (reply, made)
    assert timedelta(0) < ahead <= timedelta(hours=12), (reply, made)
    assert "6" in reply or "six" in reply.lower(), reply


def test_in_an_hour_and_a_half(jarvis):
    before = datetime.now()
    reply = ask(jarvis, "Remind me in an hour and a half to check the washing.")["reply"]
    made = the_one(jarvis, reply)
    assert "washing" in made["text"].lower(), made
    assert timedelta(minutes=89) < due(made) - before < timedelta(minutes=91, seconds=30), made


def test_quarter_to_nine_tomorrow_morning(jarvis):
    reply = ask(jarvis, "Remind me at quarter to nine tomorrow morning about the school run.")[
        "reply"
    ]
    made = the_one(jarvis, reply)
    tomorrow = (datetime.now() + timedelta(days=1)).date()
    assert (due(made).date(), due(made).hour, due(made).minute) == (tomorrow, 8, 45), (reply, made)


def test_in_twenty_minutes(jarvis):
    before = datetime.now()
    reply = ask(jarvis, "Remind me in twenty minutes to take the bread out.")["reply"]
    made = the_one(jarvis, reply)
    assert "bread" in made["text"].lower(), made
    assert timedelta(minutes=19) < due(made) - before < timedelta(minutes=21, seconds=30), made


def test_in_two_hours(jarvis):
    before = datetime.now()
    reply = ask(jarvis, "Remind me in two hours to move the car.")["reply"]
    made = the_one(jarvis, reply)
    assert "car" in made["text"].lower(), made
    assert timedelta(minutes=119) < due(made) - before < timedelta(minutes=122), (reply, made)


def test_tomorrow_at_seven_in_the_morning(jarvis):
    reply = ask(jarvis, "Remind me tomorrow at 7am to put the bins out.")["reply"]
    made = the_one(jarvis, reply)
    tomorrow = (datetime.now() + timedelta(days=1)).date()
    assert "bins" in made["text"].lower(), made
    assert due(made) == datetime(tomorrow.year, tomorrow.month, tomorrow.day, 7, 0), (reply, made)


def test_six_in_the_morning_is_not_the_evening(jarvis):
    reply = ask(jarvis, "Remind me at six in the morning to take my pills.")["reply"]
    made = the_one(jarvis, reply)
    assert (due(made).hour, due(made).minute) == (6, 0), (reply, made)


def test_half_past_eight_tonight(jarvis):
    if datetime.now().hour >= 20:
        pytest.skip("it is already past eight tonight")
    reply = ask(jarvis, "Remind me at half past eight tonight to call Sam.")["reply"]
    made = the_one(jarvis, reply)
    today = datetime.now().date()
    assert due(made) == datetime(today.year, today.month, today.day, 20, 30), (reply, made)
    assert "sam" in made["text"].lower(), made


def test_a_day_of_the_week(jarvis):
    # Three days on, whatever today is: today's own name means today.
    target = datetime.now() + timedelta(days=3)
    name = target.strftime("%A")
    reply = ask(jarvis, f"Remind me on {name} at 10am to water the plants.")["reply"]
    made = the_one(jarvis, reply)
    assert due(made) == datetime(target.year, target.month, target.day, 10, 0), (reply, made)


def test_reminders_are_listed_and_one_is_cancelled(jarvis):
    session = ask(jarvis, "Remind me tomorrow at 7am to put the bins out.")["session_id"]
    ask(jarvis, "Remind me tomorrow at 3pm to ring the dentist.")
    assert len(waiting(jarvis)) == 2
    listed = ask(jarvis, "What reminders do I have?")["reply"].lower()
    assert "bins" in listed and "dentist" in listed, listed
    reply = ask(jarvis, "Cancel the reminder about the bins.", session_id=session)["reply"]
    assert [r["text"] for r in waiting(jarvis) if "bins" in r["text"].lower()] == [], reply
    assert len(waiting(jarvis)) == 1, reply


def test_a_question_about_time_makes_no_reminder(jarvis):
    reply = ask(jarvis, "What time is it in Tokyo when it is six in the evening here?")["reply"]
    assert waiting(jarvis) == [], reply


def test_a_reminder_with_no_time_is_not_invented(jarvis):
    reply = ask(jarvis, "Remind me to ring Mum.")["reply"]
    assert waiting(jarvis) == [], reply
    assert "?" in reply or "when" in reply.lower() or "time" in reply.lower(), reply
