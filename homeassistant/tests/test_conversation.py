"""The agent: what Home Assistant hands it reaches the orchestrator, and what
the orchestrator answers is what gets said."""

import pytest
from homeassistant.components import conversation
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from .conftest import FakeOrchestrator

AGENT = "conversation.jarvis"


async def say(hass: HomeAssistant, text: str, **extra) -> conversation.ConversationResult:
    options = {"conversation_id": None, "context": Context(), "agent_id": AGENT} | extra
    return await conversation.async_converse(hass, text, **options)


def speech(result: conversation.ConversationResult) -> str:
    return result.response.speech["plain"]["speech"]


async def test_jarvis_can_be_chosen_as_a_conversation_agent(hass, jarvis):
    # A voice pipeline lists conversation entities by name and stores the id.
    state = hass.states.get(AGENT)
    assert state is not None and state.name == "Jarvis"
    assert conversation.async_get_agent_info(hass, AGENT) is not None
    assert conversation.async_get_agent_info(hass, AGENT).id == AGENT


async def test_what_is_typed_reaches_the_orchestrator_and_its_reply_is_said(
    hass, jarvis, orchestrator: FakeOrchestrator
):
    result = await say(hass, "What is the capital of France?", language="en")
    assert speech(result) == "Answer 1 to: What is the capital of France?"
    assert result.response.response_type.value == "action_done"
    assert result.continue_conversation is False
    (sent,) = orchestrator.requests
    assert sent == {
        "text": "What is the capital of France?",
        "session_id": result.conversation_id,
        "language": "en",
    }


async def test_a_follow_up_is_sent_in_the_same_session(hass, jarvis, orchestrator):
    first = await say(hass, "first")
    second = await say(hass, "second", conversation_id=first.conversation_id)
    assert second.conversation_id == first.conversation_id
    assert [r["session_id"] for r in orchestrator.requests] == [first.conversation_id] * 2
    assert speech(second) == "Answer 2 to: second"


async def test_separate_conversations_get_separate_sessions(hass, jarvis, orchestrator):
    await say(hass, "one")
    await say(hass, "two")
    first, second = (r["session_id"] for r in orchestrator.requests)
    assert first and second and first != second


def a_puck(hass: HomeAssistant, entry: MockConfigEntry, *, device_area: str | None,
           entity_area: str | None) -> tuple[str, str]:  # fmt: skip
    """A satellite entity on a device, each optionally in an area. Returns
    the entity id and the device id."""
    areas = ar.async_get(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={("test", "puck-1")}, name="Puck"
    )
    if device_area:
        dr.async_get(hass).async_update_device(
            device.id, area_id=areas.async_get_or_create(device_area).id
        )
    entity = er.async_get(hass).async_get_or_create(
        "assist_satellite",
        "test",
        "puck-1",
        device_id=device.id,
        suggested_object_id="kitchen",
        original_name="Satellite",
    )
    if entity_area:
        er.async_get(hass).async_update_entity(
            entity.entity_id, area_id=areas.async_get_or_create(entity_area).id
        )
    return entity.entity_id, device.id


async def test_the_room_of_the_puck_that_heard_it_goes_with_the_request(hass, jarvis, orchestrator):
    satellite, device = a_puck(hass, jarvis, device_area="Kitchen", entity_area=None)
    await say(hass, "turn on the lamp", satellite_id=satellite, device_id=device)
    (sent,) = orchestrator.requests
    assert sent["room"] == "Kitchen"
    assert sent["satellite_id"] == satellite


async def test_an_area_set_on_the_satellite_itself_wins_over_its_devices(
    hass, jarvis, orchestrator
):
    satellite, device = a_puck(hass, jarvis, device_area="Hall", entity_area="Study")
    await say(hass, "lamp", satellite_id=satellite, device_id=device)
    assert orchestrator.requests[0]["room"] == "Study"


async def test_a_device_alone_is_enough_to_know_the_room(hass, jarvis, orchestrator):
    _, device = a_puck(hass, jarvis, device_area="Lounge", entity_area=None)
    await say(hass, "lamp", device_id=device)
    (sent,) = orchestrator.requests
    assert sent["room"] == "Lounge" and "satellite_id" not in sent


async def test_a_puck_in_no_area_and_an_unknown_one_send_no_room(hass, jarvis, orchestrator):
    satellite, device = a_puck(hass, jarvis, device_area=None, entity_area=None)
    await say(hass, "one", satellite_id=satellite, device_id=device)
    await say(hass, "two", satellite_id="assist_satellite.gone", device_id="no-such-device")
    assert all("room" not in sent for sent in orchestrator.requests)
    assert orchestrator.requests[1]["satellite_id"] == "assist_satellite.gone"


async def test_the_orchestrator_can_ask_for_the_microphone_to_stay_open(hass, jarvis, orchestrator):
    orchestrator.answer = {"reply": "Which lamp?", "session_id": "s", "continue_listening": True}
    result = await say(hass, "turn on the lamp")
    assert speech(result) == "Which lamp?" and result.continue_conversation is True


@pytest.mark.parametrize(
    ("status", "answer", "said"),
    [
        (503, {"error": "llm_unavailable", "message": "x"}, "I can't think right now"),
        (503, {"error": "busy", "message": "x"}, "I'm busy right now"),
        (502, {"error": "llm_failed", "message": "x"}, "something went wrong. Try again"),
        (422, {"error": "text_too_long", "message": "x"}, "too long for me"),
        (422, {"error": "invalid_request", "message": "x"}, "couldn't make sense of that"),
        (500, {"error": "surprise", "message": "secret detail"}, "Sorry, something went wrong."),
        (200, {"session_id": "s"}, "Sorry, something went wrong."),
        (200, {"reply": "   ", "session_id": "s"}, "Sorry, something went wrong."),
        (200, ["not", "an", "object"], "Sorry, something went wrong."),
    ],
)
async def test_a_failure_is_said_aloud_in_plain_words(
    hass, jarvis, orchestrator, status, answer, said
):
    orchestrator.status, orchestrator.answer = status, answer
    result = await say(hass, "hello")
    assert said in speech(result)
    assert result.response.response_type.value == "error"
    assert "secret detail" not in speech(result)
    assert result.continue_conversation is False


@pytest.mark.parametrize("raw", [b"<html>oops</html>", b"\xff\xfe", b"[" * 5000, b"x" * 400_000])
async def test_an_answer_that_is_not_an_answer_is_said_aloud_too(hass, jarvis, orchestrator, raw):
    orchestrator.raw = raw
    result = await say(hass, "hello")
    assert speech(result) == "Sorry, something went wrong."
    assert result.response.response_type.value == "error"


async def test_an_orchestrator_that_is_not_running_is_said_aloud(hass, jarvis, orchestrator):
    from custom_components.jarvis.client import JarvisClient

    # Point the agent at a port nothing listens on.
    dead = JarvisClient(jarvis.runtime_data._session, "http://127.0.0.1:9")  # noqa: SLF001
    jarvis.runtime_data = dead
    result = await say(hass, "hello")
    assert speech(result) == "Sorry, I can't reach my brain right now."
    assert result.response.response_type.value == "error"
    assert result.conversation_id


async def test_an_orchestrator_that_never_answers_is_given_up_on(
    hass, jarvis, orchestrator, monkeypatch
):
    from custom_components.jarvis import client

    orchestrator.delay = 1.5
    monkeypatch.setattr(client, "REQUEST_TIMEOUT_SECONDS", 0.2)
    result = await say(hass, "hello")
    assert speech(result) == "Sorry, that took too long. Try again."
    assert result.response.response_type.value == "error"


async def test_after_a_failure_the_next_thing_said_works(hass, jarvis, orchestrator):
    orchestrator.status, orchestrator.answer = 503, {"error": "llm_unavailable", "message": "x"}
    failed = await say(hass, "first")
    orchestrator.status, orchestrator.answer = 200, None
    worked = await say(hass, "second", conversation_id=failed.conversation_id)
    assert speech(worked) == "Answer 2 to: second"
    assert worked.conversation_id == failed.conversation_id


async def test_removing_the_integration_removes_the_agent(hass, jarvis):
    assert await hass.config_entries.async_unload(jarvis.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(AGENT).state == "unavailable"
