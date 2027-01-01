"""Reminders through the whole service over real HTTP, with a stand-in
Home Assistant: made, kept across a restart, and delivered."""

import asyncio
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from jarvis_orchestrator.app import create_app
from jarvis_orchestrator.config import Settings
from tests.fakes import serve

TOKEN = "token-for-the-stand-in"


class FakeHomeAssistant:
    """A real HTTP server that takes Home Assistant's service calls."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.down = False
        # Calls turned away while it was down.
        self.refused = 0
        # How long an announcement takes to be spoken.
        self.speaking_seconds = 0.0
        # Pucks that are switched on.
        self.pucks = {"assist_satellite.kitchen"}
        self.app = FastAPI()
        self.app.post("/api/services/{domain}/{action}")(self._service)
        self.app.get("/api/states/{entity_id}")(self._state)

    async def _state(self, entity_id: str, request: Request):
        if request.headers.get("authorization") != f"Bearer {TOKEN}":
            return JSONResponse({"message": "unauthorized"}, status_code=401)
        state = "idle" if entity_id in self.pucks else "unavailable"
        return JSONResponse({"entity_id": entity_id, "state": state})

    async def _service(self, domain: str, action: str, request: Request):
        if request.headers.get("authorization") != f"Bearer {TOKEN}":
            return JSONResponse({"message": "unauthorized"}, status_code=401)
        if self.down:
            self.refused += 1
            return JSONResponse({"message": "starting"}, status_code=503)
        if action == "announce":
            await asyncio.sleep(self.speaking_seconds)
        self.calls.append((f"{domain}.{action}", await request.json()))
        return JSONResponse([])

    def wait_for_calls(self, count: int, seconds: float = 10) -> list[tuple[str, dict]]:
        deadline = time.monotonic() + seconds
        while len(self.calls) < count and time.monotonic() < deadline:
            time.sleep(0.02)
        return self.calls


@pytest.fixture
def home_assistant() -> Iterator[tuple[FakeHomeAssistant, str]]:
    fake = FakeHomeAssistant()
    with serve(fake.app) as url:
        yield fake, url


@pytest.fixture
def settings(tmp_path, home_assistant) -> Settings:
    token = tmp_path / "ha-token"
    token.write_text(TOKEN)
    return Settings(
        _env_file=None,
        llm_base_url="http://127.0.0.1:9/v1",  # never called
        reminders_file=str(tmp_path / "reminders.db"),
        ha_url=home_assistant[1],
        ha_token_file=str(token),
        reminder_retry_seconds=0.2,
    )


@contextmanager
def running(settings: Settings, **extra) -> Iterator[httpx.Client]:
    with (
        serve(create_app(settings, **extra)) as url,
        httpx.Client(base_url=url, timeout=10) as http,
    ):
        yield http


def in_seconds(seconds: float) -> str:
    return datetime.fromtimestamp(time.time() + seconds, UTC).isoformat()


def remind(http: httpx.Client, text: str, seconds: float, **fields) -> dict:
    response = http.post("/v1/reminders", json={"text": text, "due": in_seconds(seconds), **fields})
    assert response.status_code == 201, response.text
    return response.json()


def test_a_reminder_is_announced_on_the_puck_it_came_from(settings, home_assistant):
    fake, _ = home_assistant
    with running(settings) as http:
        made = remind(
            http, "ring Mum", 0.3, room="Kitchen", satellite_id="assist_satellite.kitchen"
        )
        assert fake.wait_for_calls(1) == [
            (
                "assist_satellite.announce",
                {"entity_id": "assist_satellite.kitchen", "message": "Reminder: ring Mum."},
            )
        ]
        for _ in range(100):
            listed = http.get("/v1/reminders?state=delivered").json()["reminders"]
            if listed:
                break
            time.sleep(0.02)
        assert [(r["id"], r["how"]) for r in listed] == [(made["id"], "announced")]
        assert http.get("/v1/reminders").json() == {"reminders": []}


def test_with_no_puck_it_is_shown_in_home_assistant(settings, home_assistant):
    fake, _ = home_assistant
    with running(settings) as http:
        made = remind(http, "ring Mum", 0.3)
        assert fake.wait_for_calls(1) == [
            (
                "persistent_notification.create",
                {
                    "title": "Jarvis reminder",
                    "message": "Reminder: ring Mum.",
                    "notification_id": f"jarvis_reminder_{made['id']}",
                },
            )
        ]


def test_a_reminder_made_before_a_restart_fires_after_it(settings, home_assistant):
    fake, _ = home_assistant
    with running(settings) as http:
        made = remind(http, "ring Mum", 1.5, satellite_id="assist_satellite.kitchen")
        # On disk by the time it was answered, not when the service stops.
        db = sqlite3.connect(settings.reminders_file)
        assert db.execute("SELECT id, text, state FROM reminders").fetchall() == [
            (made["id"], "ring Mum", "pending")
        ]
        db.close()
    # The service is stopped, with the reminder still waiting.
    assert fake.calls == []
    with running(settings) as http:
        assert [r["id"] for r in http.get("/v1/reminders").json()["reminders"]] == [made["id"]]
        assert fake.wait_for_calls(1) == [
            (
                "assist_satellite.announce",
                {"entity_id": "assist_satellite.kitchen", "message": "Reminder: ring Mum."},
            )
        ]


def test_one_that_fell_due_while_off_is_said_late_at_start(settings, home_assistant):
    fake, _ = home_assistant
    with running(settings) as http:
        remind(http, "ring Mum", 0.5)
    # Started again twenty minutes after it was due.
    with running(settings, clock=lambda: time.time() + 20 * 60):
        ((action, data),) = fake.wait_for_calls(1)
    assert action == "persistent_notification.create"
    assert data["message"].startswith("A reminder that was due at ")
    assert data["message"].endswith(": ring Mum.")
    # The time itself is said in local words; the unit tests check those.


def test_one_that_fell_due_long_ago_while_off_is_missed_not_said(settings, home_assistant):
    fake, _ = home_assistant
    with running(settings) as http:
        made = remind(http, "ring Mum", 0.5)
    with running(settings, clock=lambda: time.time() + 2 * 3600) as http:
        for _ in range(100):
            missed = http.get("/v1/reminders?state=missed").json()["reminders"]
            if missed:
                break
            time.sleep(0.02)
        assert [r["id"] for r in missed] == [made["id"]]
        assert http.get("/v1/reminders").json() == {"reminders": []}
    assert fake.calls == []


def test_a_cancelled_reminder_does_not_fire(settings, home_assistant):
    fake, _ = home_assistant
    with running(settings) as http:
        made = remind(http, "ring Mum", 0.4)
        assert http.delete(f"/v1/reminders/{made['id']}").status_code == 200
        kept = remind(http, "feed the cat", 0.6)
        calls = fake.wait_for_calls(1)
        time.sleep(0.3)
    assert [data["notification_id"] for _, data in calls] == [f"jarvis_reminder_{kept['id']}"]


def test_home_assistant_being_down_delays_a_reminder_and_does_not_lose_it(settings, home_assistant):
    fake, _ = home_assistant
    fake.down = True
    with running(settings) as http:
        made = remind(http, "ring Mum", 0.2)
        time.sleep(0.8)
        assert fake.calls == []
        # Tried, and tried again.
        assert fake.refused >= 2
        assert [r["id"] for r in http.get("/v1/reminders").json()["reminders"]] == [made["id"]]
        fake.down = False
        assert len(fake.wait_for_calls(1)) == 1


def test_a_puck_that_is_switched_off_gets_a_notification_instead(settings, home_assistant):
    fake, _ = home_assistant
    with running(settings) as http:
        remind(http, "ring Mum", 0.2, satellite_id="assist_satellite.bedroom")
        assert [action for action, _ in fake.wait_for_calls(1)] == [
            "persistent_notification.create"
        ]


def test_with_no_home_assistant_a_reminder_fires_into_the_log(tmp_path, caplog):
    import logging

    settings = Settings(
        _env_file=None,
        llm_base_url="http://127.0.0.1:9/v1",
        reminders_file=str(tmp_path / "reminders.db"),
    )
    with (
        caplog.at_level(logging.WARNING, logger="jarvis_orchestrator.reminders"),
        running(settings) as http,
    ):
        made = remind(http, "ring Mum", 0.2, room="Kitchen")
        for _ in range(100):
            delivered = http.get("/v1/reminders?state=delivered").json()["reminders"]
            if delivered:
                break
            time.sleep(0.02)
    assert [(r["id"], r["how"]) for r in delivered] == [(made["id"], "logged")]
    assert "with nothing to speak through: Reminder: ring Mum." in caplog.text


def test_the_service_answers_while_a_reminder_is_being_spoken(settings, home_assistant):
    fake, _ = home_assistant
    fake.speaking_seconds = 1.5
    with running(settings) as http:
        slow = remind(http, "ring Mum", 0.1, satellite_id="assist_satellite.kitchen")
        time.sleep(0.5)
        started = time.monotonic()
        assert http.get("/healthz").json()["status"] == "ok"
        other = remind(http, "feed the cat", 60)
        assert http.delete(f"/v1/reminders/{other['id']}").status_code == 200
        assert time.monotonic() - started < 1
        # Still being spoken: not yet recorded as delivered.
        assert [r["id"] for r in http.get("/v1/reminders").json()["reminders"]] == [slow["id"]]


def test_home_assistant_is_found_in_the_tool_servers_when_no_address_is_set(
    tmp_path, home_assistant
):
    """What deploy/setup.sh writes for Home Assistant's tools is enough."""
    fake, url = home_assistant
    token = tmp_path / "ha-token"
    token.write_text(TOKEN)
    tools = tmp_path / "tools.toml"
    tools.write_text(
        f'[servers.home-assistant]\nurl = "{url}/api/mcp/assist"\ntoken_file = "{token}"\n'
    )
    settings = Settings(
        _env_file=None,
        llm_base_url="http://127.0.0.1:9/v1",
        reminders_file=str(tmp_path / "reminders.db"),
        tools_config=str(tools),
        tool_connect_timeout_seconds=1,
    )
    with running(settings) as http:
        remind(http, "ring Mum", 0.2)
        assert [action for action, _ in fake.wait_for_calls(1)] == [
            "persistent_notification.create"
        ]


def test_an_address_that_is_set_wins_over_the_tool_servers(tmp_path, settings, home_assistant):
    fake, _ = home_assistant
    other_token = tmp_path / "other-token"
    other_token.write_text("a-token-for-somewhere-else")
    tools = tmp_path / "tools.toml"
    tools.write_text(
        '[servers.home-assistant]\nurl = "http://127.0.0.1:9/api/mcp"\n'
        f'token_file = "{other_token}"\n'
    )
    with running(
        settings.model_copy(update={"tools_config": str(tools), "tool_connect_timeout_seconds": 1})
    ) as http:
        remind(http, "ring Mum", 0.2)
        # The fake refuses any token but the one set beside the address.
        assert len(fake.wait_for_calls(1)) == 1


def test_only_a_real_puck_is_remembered_for_a_room(tmp_path, home_assistant):
    fake, url = home_assistant
    token = tmp_path / "ha-token"
    token.write_text(TOKEN)
    from tests.fakes import FakeLLMServer

    llm = FakeLLMServer()
    with serve(llm.app) as llm_url:
        settings = Settings(
            _env_file=None,
            llm_base_url=f"{llm_url}/v1",
            reminders_file=str(tmp_path / "reminders.db"),
            ha_url=url,
            ha_token_file=str(token),
        )
        with running(settings) as http:
            for satellite in ("assist_satellite.kitchen", "not a puck"):
                http.post(
                    "/v1/converse",
                    json={"text": "hello", "room": "Kitchen", "satellite_id": satellite},
                ).raise_for_status()
            remind(http, "ring Mum", 0.2, room="Kitchen")
            remind(http, "feed the cat", 0.3, room="Hall")
            calls = fake.wait_for_calls(2)
    assert [action for action, _ in calls] == [
        "assist_satellite.announce",
        "persistent_notification.create",
    ]
    assert calls[0][1]["entity_id"] == "assist_satellite.kitchen"
