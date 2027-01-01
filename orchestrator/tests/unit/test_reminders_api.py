"""The reminders interface, with the service in-process."""

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from jarvis_orchestrator.app import create_app
from jarvis_orchestrator.config import Settings
from jarvis_orchestrator.reminders import ReminderStoreError
from tests.fakes import FakeLLM

NOW = datetime(2027, 1, 4, 1, 0, tzinfo=UTC).timestamp()


@pytest.fixture
def http():
    app = create_app(Settings(_env_file=None, max_reminders=3), llm=FakeLLM(), clock=lambda: NOW)
    with TestClient(app) as client:
        yield client


def test_a_reminder_is_made_listed_and_cancelled(http):
    made = http.post(
        "/v1/reminders",
        json={
            "text": "ring Mum",
            "due": "2027-01-04T18:00:00+13:00",
            "room": "Kitchen",
            "satellite_id": "assist_satellite.kitchen",
        },
    )
    assert made.status_code == 201
    assert made.json() == {
        "id": 1,
        "text": "ring Mum",
        "due": "2027-01-04T05:00:00Z",
        "room": "Kitchen",
        "state": "pending",
        "how": None,
        "finished": None,
    }
    assert http.get("/v1/reminders").json() == {"reminders": [made.json()]}

    cancelled = http.delete("/v1/reminders/1")
    assert cancelled.status_code == 200
    assert cancelled.json()["state"] == "cancelled"
    assert http.get("/v1/reminders").json() == {"reminders": []}
    assert [r["id"] for r in http.get("/v1/reminders?state=cancelled").json()["reminders"]] == [1]
    assert [r["id"] for r in http.get("/v1/reminders?state=all").json()["reminders"]] == [1]


def test_cancelling_what_is_not_waiting(http):
    assert http.delete("/v1/reminders/5").status_code == 404
    assert http.delete("/v1/reminders/5").json()["error"] == "not_found"
    http.post("/v1/reminders", json={"text": "x", "due": "2027-01-04T05:00:00Z"})
    http.delete("/v1/reminders/1")
    again = http.delete("/v1/reminders/1")
    assert (again.status_code, again.json()["error"]) == (409, "not_pending")
    assert http.delete("/v1/reminders/not-a-number").status_code == 422
    # More than the file can hold as an id.
    assert http.delete("/v1/reminders/9223372036854775808").status_code == 422
    assert http.delete("/v1/reminders/0").status_code == 422


@pytest.mark.parametrize(
    ("body", "code", "message"),
    [
        ({"text": "x", "due": "2027-01-04T00:59:00Z"}, "invalid_reminder", "already passed"),
        ({"text": "  ", "due": "2027-01-04T05:00:00Z"}, "invalid_reminder", "something to say"),
        ({"text": "x" * 201, "due": "2027-01-04T05:00:00Z"}, "invalid_reminder", "200"),
        # A time with no offset is not a moment.
        ({"text": "x", "due": "2027-01-04T18:00:00"}, "invalid_request", "due"),
        ({"text": "x", "due": "six o'clock"}, "invalid_request", "due"),
        ({"text": "x"}, "invalid_request", "due"),
        ({"due": "2027-01-04T05:00:00Z"}, "invalid_request", "text"),
    ],
)
def test_a_reminder_that_cannot_be_made_is_refused_in_the_usual_shape(http, body, code, message):
    response = http.post("/v1/reminders", json=body)
    assert response.status_code == 422
    assert response.json()["error"] == code
    assert message in response.json()["message"]
    assert http.get("/v1/reminders?state=all").json() == {"reminders": []}


def test_an_unknown_state_is_refused(http):
    assert http.get("/v1/reminders?state=lost").status_code == 422


def test_the_limit_on_waiting_reminders_is_the_setting(http):
    for n in range(3):
        assert (
            http.post(
                "/v1/reminders", json={"text": f"r{n}", "due": "2027-01-04T05:00:00Z"}
            ).status_code
            == 201
        )
    full = http.post("/v1/reminders", json={"text": "r3", "due": "2027-01-04T05:00:00Z"})
    assert (full.status_code, full.json()["error"]) == (422, "invalid_reminder")


def test_a_reminders_file_that_cannot_be_used_stops_the_service_before_it_starts(tmp_path):
    bad = tmp_path / "reminders.db"
    bad.write_text("not a database at all, " * 50)
    with pytest.raises(ReminderStoreError):
        create_app(Settings(_env_file=None, reminders_file=str(bad)), llm=FakeLLM())


def test_a_reminders_file_that_would_keep_nothing_is_refused():
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Settings(_env_file=None, reminders_file=":memory:")
