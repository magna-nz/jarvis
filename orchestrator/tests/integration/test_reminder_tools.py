"""The reminders tool server against the real service.

First the server alone, as an MCP client sees it, calling a running
orchestrator. Then the whole chain: a stand-in LLM asks for the tool, the
orchestrator starts the server as a process, and the reminder is made with
the room and the puck of the request.
"""

import json
import time
from collections.abc import Iterator
from datetime import datetime, timedelta

import httpx
import pytest
from mcp import Client

from jarvis_orchestrator.app import create_app
from jarvis_orchestrator.config import Settings
from jarvis_orchestrator.reminder_tools import build_server
from tests.fakes import FakeLLMServer, serve


@pytest.fixture
def service(tmp_path) -> Iterator[str]:
    settings = Settings(
        _env_file=None,
        llm_base_url="http://127.0.0.1:9/v1",  # never called
        reminders_file=str(tmp_path / "reminders.db"),
    )
    with serve(create_app(settings)) as url:
        yield url


@pytest.fixture
def tools(service) -> str:
    """The address the tool server is to call. Each call below opens the
    server afresh: it keeps nothing between calls."""
    return service


async def call(url: str, name: str, **arguments) -> tuple[str, bool]:
    async with Client(build_server(url)) as client:
        result = await client.call_tool(name, arguments)
    return result.content[0].text, bool(result.is_error)


def reminders(service: str, state: str = "pending") -> list[dict]:
    return httpx.get(f"{service}/v1/reminders", params={"state": state}).json()["reminders"]


def due(reminder: dict) -> datetime:
    return datetime.fromisoformat(reminder["due"]).astimezone().replace(tzinfo=None)


async def test_the_three_tools_are_offered(tools):
    async with Client(build_server(tools)) as client:
        offered = {tool.name: tool for tool in (await client.list_tools()).tools}
    assert set(offered) == {"create", "list", "cancel"}
    assert "room" in offered["create"].input_schema["properties"]
    assert offered["create"].input_schema["required"] == ["text"]


async def test_a_reminder_in_minutes(tools, service):
    before = datetime.now()
    text, failed = await call(tools, "create", text="take the bread out", from_now=20)
    assert not failed
    assert text.startswith("Reminder set for ") and text.endswith(": take the bread out.")
    (made,) = reminders(service)
    assert timedelta(minutes=19, seconds=55) < due(made) - before < timedelta(minutes=20, seconds=5)


async def test_a_reminder_at_a_time_said_back_in_words(tools, service):
    text, failed = await call(tools, "create", text="ring Mum", time="6pm", day="tomorrow")
    assert (text, failed) == ("Reminder set for 6 PM tomorrow: ring Mum.", False)
    (made,) = reminders(service)
    tomorrow = (datetime.now() + timedelta(days=1)).date()
    assert due(made) == datetime(tomorrow.year, tomorrow.month, tomorrow.day, 18, 0)


async def test_at_six_is_the_next_six(tools, service):
    await call(tools, "create", text="ring Mum", time="6")
    (made,) = reminders(service)
    ahead = due(made) - datetime.now()
    assert timedelta(0) < ahead <= timedelta(hours=12)
    assert (due(made).hour % 12, due(made).minute) == (6, 0)


async def test_words_with_a_comma_are_said_back_whole(tools):
    text, _ = await call(tools, "create", text="visit Bob, at home", time="6pm", day="tomorrow")
    assert text == "Reminder set for 6 PM tomorrow: visit Bob, at home."


@pytest.mark.parametrize(
    ("said", "minutes"),
    [("an hour and a half", 90), ("20 minutes", 20), ("two hours", 120), ("half an hour", 30)],
)
async def test_a_length_of_time_is_taken_as_it_was_said(tools, service, said, minutes):
    before = datetime.now()
    text, failed = await call(tools, "create", text="check the washing", from_now=said)
    assert not failed, text
    (made,) = reminders(service)
    ahead = due(made) - before
    assert timedelta(minutes=minutes, seconds=-5) < ahead < timedelta(minutes=minutes, seconds=5)


async def test_a_time_of_day_sent_with_a_length_of_time_is_not_used(tools, service):
    # Measured: for "in an hour and a half" a small model also sends a time
    # it worked out, "18:30" or "18:08". The length of time is what was said.
    before = datetime.now()
    text, failed = await call(
        tools, "create", text="check the washing", from_now="an hour and a half", time="18:08",
        day="Saturday",
    )  # fmt: skip
    assert not failed, text
    (made,) = reminders(service)
    assert timedelta(minutes=89) < due(made) - before < timedelta(minutes=91)


@pytest.mark.parametrize(
    ("arguments", "hour", "minute"),
    [
        ({"time": "quarter to nine", "day": "tomorrow", "from_now": "morning"}, 8, 45),
        # Without the stray word, three tomorrow is the afternoon.
        ({"time": "3", "day": "tomorrow", "from_now": "morning"}, 3, 0),
        ({"time": "7", "day": "tomorrow", "from_now": "a.m."}, 7, 0),
        ({"time": "7", "day": "tomorrow", "from_now": "pm"}, 19, 0),
        ({"time": "8 p. m.", "day": "tomorrow", "from_now": "morning"}, 20, 0),
        # Twelve in the minutes is not twelve o'clock.
        ({"time": "7:12", "day": "tomorrow", "from_now": "night"}, 19, 12),
        # The time says enough: the stray word is not allowed to spoil it.
        ({"time": "18:30", "day": "tomorrow", "from_now": "am"}, 18, 30),
        ({"time": "noon", "day": "tomorrow", "from_now": "am"}, 12, 0),
        ({"time": "quarter to nine", "day": "tomorrow", "from_now": "in the evening"}, 20, 45),
        ({"time": "8", "day": "tomorrow", "from_now": "night"}, 20, 0),
        # The time or the day already says which half: the stray word adds nothing.
        ({"time": "8pm", "day": "tomorrow", "from_now": "evening"}, 20, 0),
        ({"time": "8", "day": "tomorrow morning", "from_now": "morning"}, 8, 0),
    ],
)
async def test_a_part_of_the_day_in_the_wrong_place_is_read_with_the_time(
    tools, service, arguments, hour, minute
):
    text, failed = await call(tools, "create", text="the school run", **arguments)
    assert not failed, text
    (made,) = reminders(service)
    assert (due(made).hour, due(made).minute) == (hour, minute)


async def test_a_part_of_the_day_alone_is_not_a_time(tools, service):
    text, failed = await call(tools, "create", text="ring Mum", from_now="morning")
    assert failed and "not a length of time" in text
    assert reminders(service) == []


async def test_nought_is_no_length_of_time(tools, service):
    # A model fills in 0 for "not this one" beside a time of day.
    text, failed = await call(tools, "create", text="ring Mum", time="6pm", day="tomorrow",
                              from_now=0)  # fmt: skip
    assert not failed, text
    (made,) = reminders(service)
    assert (due(made).hour, due(made).minute) == (18, 0)


async def test_true_is_not_a_number_of_minutes(tools, service):
    text, failed = await call(tools, "create", text="ring Mum", time="6pm", from_now=True)
    assert failed
    assert reminders(service) == []


async def test_the_room_is_kept_and_the_words_are_tidied(tools, service):
    await call(tools, "create", text="Remind me to ring Mum", from_now=5, room="Kitchen")
    (made,) = reminders(service)
    assert (made["text"], made["room"]) == ("ring Mum", "Kitchen")


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"text": "ring Mum"}, "needs a time"),
        ({"text": "ring Mum", "time": "whenever"}, "not a time"),
        ({"text": "ring Mum", "from_now": "6"}, "not a length of time"),
        ({"text": "ring Mum", "from_now": "soon"}, "not a length of time"),
        ({"text": "ring Mum", "from_now": -5}, "number of minutes"),
        ({"text": "ring Mum", "time": "9", "day": "tonight", "from_now": 9}, "not both"),
        ({"text": "ring Mum", "time": "6", "from_now": 6}, "not both"),
        (
            {"text": "ring Mum", "time": "7", "day": "tomorrow", "from_now": "0700 hours"},
            "not a length of time",
        ),
        ({"text": "  ", "from_now": 5}, "something to say"),
        ({"text": "x" * 300, "from_now": 5}, "200 characters"),
    ],
)
async def test_a_reminder_that_cannot_be_set_says_why(tools, service, arguments, message):
    text, failed = await call(tools, "create", **arguments)
    assert failed
    assert message in text
    assert reminders(service) == []


async def test_listing(tools):
    assert await call(tools, "list") == ("No reminders are waiting.", False)
    await call(tools, "create", text="ring Mum", time="6pm", day="tomorrow")
    assert await call(tools, "list") == (
        "1 reminder is waiting: ring Mum, at 6 PM tomorrow.",
        False,
    )
    await call(tools, "create", text="feed the cat", time="7am", day="tomorrow")
    assert await call(tools, "list") == (
        "2 reminders are waiting: feed the cat, at 7 AM tomorrow; ring Mum, at 6 PM tomorrow.",
        False,
    )


async def test_cancelling_by_what_it_is_for(tools, service):
    await call(tools, "create", text="ring Mum", time="6pm", day="tomorrow")
    await call(tools, "create", text="feed the cat", time="7am", day="tomorrow")
    text, failed = await call(tools, "cancel", about="the reminder to ring mum")
    assert (text, failed) == ("Cancelled: ring Mum, at 6 PM tomorrow.", False)
    assert [r["text"] for r in reminders(service)] == ["feed the cat"]
    # Nearly the words: the only one that shares any.
    text, failed = await call(tools, "cancel", about="feeding the cat")
    assert not failed
    assert reminders(service) == []


async def test_cancelling_what_is_not_clear_changes_nothing(tools, service):
    text, failed = await call(tools, "cancel", about="ring Mum")
    assert failed and "nothing to cancel" in text
    await call(tools, "create", text="ring Mum", time="6pm", day="tomorrow")
    await call(tools, "create", text="ring the dentist", time="9am", day="tomorrow")
    text, failed = await call(tools, "cancel", about="ring")
    assert failed and "more than one reminder matches" in text and "ring the dentist" in text
    for unclear in [
        "the laundry",
        # Shares a word with one of them, and means neither.
        "ring Dad",
        "call Mum",
        "all but Mum",
        "the",
        "rin",
        "Mu",
        # Begins like a word of one of them, and is another word.
        "ringtone",
        "Mummy",
        # Not a request for all of them.
        "everything",
        "reminder",
        "them",
        "the reminder",
        "my reminders",
        "",
    ]:
        text, failed = await call(tools, "cancel", about=unclear)
        assert failed and "nothing was cancelled" in text, (unclear, text)
    assert len(reminders(service)) == 2


async def test_a_number_in_the_words_is_part_of_what_is_meant(tools, service):
    await call(tools, "create", text="pick up parcel two", from_now=5)
    text, failed = await call(tools, "cancel", about="pick up parcel one")
    assert failed and "nothing was cancelled" in text
    assert len(reminders(service)) == 1


@pytest.mark.parametrize(
    ("kept", "about"),
    [
        ("feed the cat", "feeding the cat"),
        ("put the bins out", "the bins"),
        ("bake bread", "baking"),
    ],
)
async def test_another_ending_of_the_same_word_still_finds_it(tools, service, kept, about):
    await call(tools, "create", text=kept, from_now=5)
    await call(tools, "create", text="ring Mum", from_now=6)
    text, failed = await call(tools, "cancel", about=about)
    assert not failed, text
    assert [r["text"] for r in reminders(service)] == ["ring Mum"]


async def test_cancelling_all(tools, service):
    await call(tools, "create", text="ring Mum", from_now=5)
    await call(tools, "create", text="feed the cat", from_now=6)
    text, failed = await call(tools, "cancel", about="all of my reminders")
    assert not failed and text.startswith("Cancelled: ")
    assert reminders(service) == []


async def test_with_the_orchestrator_away_every_tool_says_so():
    for name, arguments in [
        ("create", {"text": "ring Mum", "from_now": 5}),
        ("list", {}),
        ("cancel", {"about": "ring Mum"}),
    ]:
        text, failed = await call("http://127.0.0.1:9", name, **arguments)
        assert failed and "could not be reached" in text


# --- the whole chain


@pytest.fixture
def llm_server() -> Iterator[tuple[FakeLLMServer, str]]:
    fake = FakeLLMServer()
    with serve(fake.app) as url:
        yield fake, url


def test_a_request_makes_a_reminder_for_its_room_and_puck(tmp_path, llm_server):
    fake, llm_url = llm_server
    # The tool server must call back to the orchestrator, whose port is not
    # known until it is listening: a fixed free one, then.
    from tests.fakes import free_port

    port = free_port()
    config = tmp_path / "tools.toml"
    config.write_text(
        "[servers.reminders]\n"
        # As deploy/setup.sh writes it: the installed command, found beside
        # the orchestrator, and told where to call back by the orchestrator.
        'command = "jarvis-tool-reminders"\n'
    )
    settings = Settings(
        _env_file=None,
        llm_base_url=f"{llm_url}/v1",
        llm_model="fake-model",
        tools_config=str(config),
        reminders_file=str(tmp_path / "reminders.db"),
        orchestrator_port=port,
    )
    import threading

    import uvicorn

    server = uvicorn.Server(
        uvicorn.Config(create_app(settings), host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 20
        url = f"http://127.0.0.1:{port}"
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"{url}/healthz").json()["tool_servers"] == {"reminders": "connected"}:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.1)
        fake.script = [
            {
                "tool_calls": [
                    (
                        "reminders__create",
                        json.dumps(
                            {
                                "text": "ring Mum",
                                "time": "6pm",
                                "day": "tomorrow",
                                # Not the model's to choose.
                                "room": "Garage",
                            }
                        ),
                    )
                ]
            },
            {"content": "I'll remind you at six tomorrow evening."},
        ]
        # Another room's puck, heard from first: not this one.
        fake.script.insert(0, {"content": "Hello."})
        httpx.post(
            f"{url}/v1/converse",
            json={"text": "hello", "room": "Bedroom", "satellite_id": "assist_satellite.bed"},
            timeout=30,
        )
        fake.requests.clear()
        response = httpx.post(
            f"{url}/v1/converse",
            json={
                "text": "remind me at six tomorrow evening to ring Mum",
                "room": "Kitchen",
                "satellite_id": "assist_satellite.kitchen",
            },
            timeout=30,
        )
        assert response.status_code == 200, response.text
        offered = {tool["function"]["name"] for tool in fake.requests[0]["tools"]}
        assert offered == {"reminders__create", "reminders__list", "reminders__cancel"}
        create = next(
            t["function"] for t in fake.requests[0]["tools"] if "create" in t["function"]["name"]
        )
        # The model is never shown the room.
        assert "room" not in create["parameters"]["properties"]
        result = fake.requests[1]["messages"][-1]
        assert result["content"] == "Reminder set for 6 PM tomorrow: ring Mum."
        (made,) = reminders(url)
        assert (made["text"], made["room"]) == ("ring Mum", "Kitchen")
        # The puck is not shown over HTTP; the file has it.
        import sqlite3

        db = sqlite3.connect(settings.reminders_file)
        assert db.execute("SELECT satellite_id FROM reminders").fetchall() == [
            ("assist_satellite.kitchen",)
        ]
        db.close()
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@pytest.mark.parametrize(
    ("a", "b", "same"),
    [
        ("feed", "feeding", True),
        ("ring", "rings", True),
        ("bake", "baking", True),
        ("card", "cards", True),
        ("car", "card", False),
        ("car", "caring", False),
        ("fee", "feed", False),
        ("bee", "bed", False),
        ("ben", "bend", False),
        ("new", "news", False),
        ("tim", "times", False),
        ("fin", "find", False),
        ("milk", "milkshake", False),
    ],
)
def test_which_words_count_as_the_same(a, b, same):
    from jarvis_orchestrator.reminder_tools import _same_word

    assert _same_word(a, b) is same
    assert _same_word(b, a) is same


def test_the_whole_description_reaches_the_model():
    # The orchestrator keeps the first thousand characters of a description.
    from jarvis_orchestrator.reminder_tools import CREATE

    assert len(" ".join(CREATE.split())) <= 1000


@pytest.mark.parametrize("time", ["12", "1230", "half past twelve"])
async def test_twelve_at_night_is_not_made_noon_by_a_stray_word(tools, service, time):
    # With no day the time's own rules give the next twelve; the word
    # "night" added to it would give noon whatever the hour is now.
    text, failed = await call(tools, "create", text="x", time=time, from_now="night")
    assert not failed, text
    (made,) = reminders(service)
    await call(tools, "cancel", about="all")
    text, failed = await call(tools, "create", text="x", time=time)
    assert not failed, text
    (same,) = reminders(service)
    assert made["due"] == same["due"]


async def test_a_length_of_time_where_the_time_of_day_goes_is_still_one(tools, service):
    before = datetime.now()
    text, failed = await call(tools, "create", text="check the washing", time="1 hour and a half")
    assert not failed, text
    (made,) = reminders(service)
    assert timedelta(minutes=89) < due(made) - before < timedelta(minutes=91)


@pytest.mark.parametrize(
    "arguments",
    [
        {"time": "1 hour and a half", "day": "tomorrow"},
        {"time": "90"},
        {"time": "18.30 hours"},
        {"time": "whenever"},
    ],
)
async def test_but_only_when_it_is_plainly_one(tools, service, arguments):
    text, failed = await call(tools, "create", text="check the washing", **arguments)
    assert failed, text
    assert reminders(service) == []


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"time": "9am", "from_now": "3 days"}, "not both"),
        ({"time": "noon", "from_now": "a week"}, "not both"),
        ({"day": "Friday", "from_now": "two days"}, "not both"),
        ({"time": "18 hours"}, "not a time"),
        ({"time": "6h"}, "not a time"),
        ({"from_now": "1.30 hours"}, "not a length of time"),
    ],
)
async def test_a_length_of_time_that_could_mean_something_else_is_refused(
    tools, service, arguments, message
):
    text, failed = await call(tools, "create", text="x", **arguments)
    assert failed and message in text, text
    assert reminders(service) == []


async def test_minutes_where_the_time_of_day_goes_are_a_length_of_time(tools, service):
    before = datetime.now()
    text, failed = await call(tools, "create", text="x", time="20 minutes")
    assert not failed, text
    (made,) = reminders(service)
    assert timedelta(minutes=19) < due(made) - before < timedelta(minutes=21)
