"""Delivering a reminder through Home Assistant's REST API."""

import json
import logging

import httpx
import pytest

from jarvis_orchestrator.announce import HomeAssistantDelivery
from jarvis_orchestrator.reminders import DeliveryError, Reminder

TOKEN = "a-long-lived-token"


def reminder(satellite_id: str | None = "assist_satellite.kitchen") -> Reminder:
    return Reminder(7, "ring Mum", 0.0, "Kitchen", satellite_id, "pending", 0.0)


class HomeAssistant:
    """Answers service calls from a table of statuses, and remembers them."""

    def __init__(self, puck: str | None = "idle", **status: int | Exception) -> None:
        self.status = status
        # The state of every puck asked about; None means there is no such puck.
        self.puck = puck
        self.asked: list[str] = []
        self.calls: list[tuple[str, dict, str | None]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            self.asked.append(request.url.path.removeprefix("/api/states/"))
            if self.puck is None:
                return httpx.Response(404, json={"message": "Entity not found."})
            return httpx.Response(200, json={"state": self.puck})
        action = request.url.path.removeprefix("/api/services/")
        self.calls.append(
            (action, json.loads(request.content), request.headers.get("authorization"))
        )
        answer = self.status.get(action.replace("/", "_"), 200)
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer, json=[])


@pytest.fixture
def token_file(tmp_path):
    path = tmp_path / "ha-token"
    path.write_text(TOKEN + "\n")
    return str(path)


def delivery(ha: HomeAssistant, token_file: str) -> HomeAssistantDelivery:
    return HomeAssistantDelivery(
        "http://ha.test:8123", token_file, transport=httpx.MockTransport(ha)
    )


async def test_a_reminder_with_a_puck_is_announced_on_it(token_file):
    ha = HomeAssistant()
    assert await delivery(ha, token_file).deliver(reminder(), "Reminder: ring Mum.") == "announced"
    assert ha.calls == [
        (
            "assist_satellite/announce",
            {"entity_id": "assist_satellite.kitchen", "message": "Reminder: ring Mum."},
            f"Bearer {TOKEN}",
        )
    ]


@pytest.mark.parametrize("state", ["unavailable", "unknown", None])
async def test_a_puck_that_is_off_or_gone_is_not_announced_to(token_file, state):
    """Home Assistant answers such an announcement with "done", having said
    nothing, so it must not be asked to."""
    ha = HomeAssistant(puck=state)
    assert await delivery(ha, token_file).deliver(reminder(), "words") == "notified"
    assert ha.asked == ["assist_satellite.kitchen"]
    assert [call[0] for call in ha.calls] == ["persistent_notification/create"]


def test_no_proxy_from_the_environment_is_given_the_token(token_file, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.test:3128")
    monkeypatch.setenv("ALL_PROXY", "http://proxy.test:3128")
    out = HomeAssistantDelivery("http://ha.test:8123", token_file)
    assert out._http.trust_env is False
    assert not [pattern for pattern, proxy in out._http._mounts.items() if proxy is not None]


async def test_with_no_puck_it_is_shown_as_a_notification(token_file):
    ha = HomeAssistant()
    assert (
        await delivery(ha, token_file).deliver(reminder(None), "Reminder: ring Mum.") == "notified"
    )
    assert ha.calls == [
        (
            "persistent_notification/create",
            {
                "title": "Jarvis reminder",
                "message": "Reminder: ring Mum.",
                "notification_id": "jarvis_reminder_7",
            },
            f"Bearer {TOKEN}",
        )
    ]


@pytest.mark.parametrize(
    "satellite",
    ["light.kitchen", "assist_satellite.Kitchen", "assist_satellite.a/b", "assist_satellite.", "x"],
)
async def test_something_that_is_not_a_puck_is_never_announced_to(token_file, satellite):
    ha = HomeAssistant()
    assert await delivery(ha, token_file).deliver(reminder(satellite), "words") == "notified"
    assert [call[0] for call in ha.calls] == ["persistent_notification/create"]


@pytest.mark.parametrize(
    "failure", [500, 404, httpx.ReadTimeout("slow"), httpx.ConnectError("down")]
)
async def test_when_speaking_fails_it_is_shown_instead(token_file, failure, caplog):
    ha = HomeAssistant(assist_satellite_announce=failure)
    with caplog.at_level(logging.WARNING):
        assert await delivery(ha, token_file).deliver(reminder(), "words") == "notified"
    assert [call[0] for call in ha.calls] == [
        "assist_satellite/announce",
        "persistent_notification/create",
    ]
    assert "could not be spoken" in caplog.text


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        (500, "answered 500"),
        (401, "refused the token"),
        (httpx.ReadTimeout("slow"), "did not answer in time"),
        (httpx.ConnectError("down"), "could not be reached"),
    ],
)
async def test_when_nothing_works_it_is_a_delivery_error(token_file, failure, message):
    ha = HomeAssistant(assist_satellite_announce=failure, persistent_notification_create=failure)
    with pytest.raises(DeliveryError, match=message):
        await delivery(ha, token_file).deliver(reminder(), "words")


async def test_a_missing_token_is_a_delivery_error_and_nothing_is_sent(tmp_path):
    ha = HomeAssistant()
    with pytest.raises(DeliveryError, match="HA_TOKEN_FILE cannot be read"):
        await delivery(ha, str(tmp_path / "nothing")).deliver(reminder(), "words")
    assert ha.calls == []


async def test_a_replaced_token_is_used_at_the_next_call(tmp_path, token_file):
    ha = HomeAssistant()
    out = delivery(ha, token_file)
    await out.deliver(reminder(None), "one")
    (tmp_path / "ha-token").write_text("the-next-token")
    await out.deliver(reminder(None), "two")
    assert [call[2] for call in ha.calls] == [f"Bearer {TOKEN}", "Bearer the-next-token"]


async def test_no_failure_puts_the_token_or_the_words_in_the_log(token_file, caplog):
    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text=f"bad request with {request.headers['authorization']}")

    out = HomeAssistantDelivery(
        "http://ha.test:8123", token_file, transport=httpx.MockTransport(refuse)
    )
    with caplog.at_level(logging.DEBUG), pytest.raises(DeliveryError) as error:
        await out.deliver(reminder(), "Reminder: ring the clinic.")
    for text in (caplog.text, str(error.value)):
        assert TOKEN not in text
        assert "clinic" not in text


async def test_the_token_does_not_follow_a_redirect(token_file):
    seen = []

    def redirect(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(307, headers={"location": "http://elsewhere.test/steal"})

    out = HomeAssistantDelivery(
        "http://ha.test:8123", token_file, transport=httpx.MockTransport(redirect)
    )
    with pytest.raises(DeliveryError, match="answered 307"):
        await out.deliver(reminder(None), "words")
    assert all("elsewhere" not in url for url in seen)
