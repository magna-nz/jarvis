"""What must hold whatever the orchestrator, or Home Assistant, hands the agent."""

import json
import logging

import pytest
from homeassistant.config_entries import SOURCE_USER
from homeassistant.data_entry_flow import FlowResultType

from custom_components.jarvis.const import CONF_URL, DOMAIN

from .conftest import FakeOrchestrator
from .test_conversation import say, speech

GOOD = {"reply": "Paris.", "session_id": "s", "continue_listening": False}


def logged(caplog) -> str:
    """What a log at its usual level would hold. At debug level Home Assistant
    itself writes down what is said."""
    return "\n".join(r.getMessage() for r in caplog.records if r.levelno >= logging.INFO)


# --- the whole answer is read, and no more than the limit


async def test_an_answer_that_arrives_in_pieces_is_read_to_the_end(hass, jarvis, orchestrator):
    whole = json.dumps(GOOD).encode()
    orchestrator.pieces = [whole[:9], whole[9:20], whole[20:]]
    assert speech(await say(hass, "hello")) == "Paris."


async def test_an_answer_with_far_too_much_after_it_is_not_an_answer(hass, jarvis, orchestrator):
    orchestrator.pieces = [json.dumps(GOOD).encode(), b" " * 400_000]
    result = await say(hass, "hello")
    assert speech(result) == "Sorry, something went wrong."


# --- nothing the orchestrator sends can break Assist or reach the log


async def test_a_reply_that_is_not_proper_text_is_not_passed_on(hass, jarvis, orchestrator, caplog):
    """Half of a character pair, which JSON can carry but Home Assistant
    cannot send on: it would fail there and log the reply."""
    caplog.set_level(logging.DEBUG)
    orchestrator.raw = b'{"reply": "my pin is 4321 \\ud800", "session_id": "s"}'
    result = await say(hass, "hello")
    assert speech(result) == "Sorry, something went wrong."
    assert result.response.response_type.value == "error"
    json.dumps(speech(result)).encode("utf-8")
    assert "4321" not in logged(caplog)


async def test_no_cookies_are_kept_or_read(hass, jarvis):
    """A cookie that cannot be read is written to the log by the cookie jar,
    name and all, and the name is the orchestrator's to choose."""
    import aiohttp

    jar = jarvis.runtime_data._session.cookie_jar  # noqa: SLF001
    assert isinstance(jar, aiohttp.DummyCookieJar)


# --- nothing is raised out of the agent


async def test_a_connection_that_cannot_be_used_is_said_aloud(hass, jarvis, orchestrator):
    jarvis.runtime_data.close()  # and used all the same
    assert jarvis.runtime_data._session.closed  # noqa: SLF001
    result = await say(hass, "hello")
    assert speech(result) == "Sorry, something went wrong."
    assert result.response.response_type.value == "error"


async def test_words_that_cannot_be_sent_are_said_aloud(hass, jarvis, orchestrator, caplog):
    caplog.set_level(logging.DEBUG)
    result = await say(hass, "pin 4321 caf\udce9")
    assert result.response.response_type.value == "error"
    assert orchestrator.requests == []
    assert "4321" not in logged(caplog)


# --- every Home Assistant conversation has one session


@pytest.mark.parametrize("given", ["", "   ", "x" * 300, "caf\udce9"])
async def test_an_id_the_orchestrator_would_not_keep_still_names_one_session(
    hass, jarvis, orchestrator, given
):
    first = await say(hass, "one", conversation_id=given)
    await say(hass, "two", conversation_id=first.conversation_id)
    sent = [request.get("session_id") for request in orchestrator.requests]
    assert len(sent) == 2 and sent[0] == sent[1]
    assert sent[0] and sent[0].strip() and len(sent[0]) <= 128


async def test_two_long_ids_that_start_alike_are_two_sessions(hass, jarvis, orchestrator):
    await say(hass, "one", conversation_id="x" * 300 + "a")
    await say(hass, "two", conversation_id="x" * 300 + "b")
    first, second = (request["session_id"] for request in orchestrator.requests)
    assert first != second


# --- the setup form


@pytest.mark.parametrize(
    "health",
    [
        {"status": "ok"},
        {"status": "ok", "service": "something-else"},
        {"status": "ok", "model": "m", "tool_servers": {}},
    ],
)
async def test_another_service_that_says_ok_is_not_taken_for_jarvis(
    hass, orchestrator: FakeOrchestrator, health
):
    orchestrator.health = health
    flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {CONF_URL: orchestrator.url}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "not_jarvis"}


async def test_giving_the_same_address_again_does_not_restart_the_agent(
    hass, jarvis, orchestrator, monkeypatch
):
    reloads = []
    monkeypatch.setattr(hass.config_entries, "async_schedule_reload", reloads.append)
    flow = await jarvis.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {CONF_URL: orchestrator.url + "/"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert reloads == []


async def test_removing_the_integration_lets_go_of_its_session(hass, jarvis):
    session = jarvis.runtime_data._session  # noqa: SLF001
    assert not session.closed
    assert await hass.config_entries.async_unload(jarvis.entry_id)
    assert session.closed


async def test_an_id_that_looks_like_a_made_up_one_cannot_join_its_conversation(
    hass, jarvis, orchestrator
):
    await say(hass, "one", conversation_id="   ")
    made = orchestrator.requests[0]["session_id"]
    await say(hass, "two", conversation_id=made)
    assert orchestrator.requests[1]["session_id"] != made


async def test_an_address_that_only_looks_right_until_it_is_kept_is_refused(hass):
    flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {CONF_URL: "http://example.com/%40"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_url"}


# --- what the verifier found


@pytest.mark.parametrize(
    "given",
    ["http://example.com /", "http://1.2.3.4\xa0/", "http://[:]/", "http://E.-", " http://a.b "],
)
def test_an_address_is_kept_only_in_a_form_that_reads_back_as_itself(given):
    from custom_components.jarvis.client import clean_url

    try:
        kept = clean_url(given)
    except ValueError:
        return
    assert clean_url(kept) == kept


@pytest.mark.parametrize(
    ("status", "health"),
    [
        (200, {"status": "starting", "service": "jarvis-orchestrator"}),
        (503, {"status": "ok", "service": "jarvis-orchestrator"}),
    ],
)
async def test_the_orchestrator_must_also_say_it_is_up(hass, orchestrator, status, health):
    orchestrator.health_status, orchestrator.health = status, health
    flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {CONF_URL: orchestrator.url}
    )
    assert result["errors"] == {"base": "not_jarvis"}


async def test_the_client_itself_refuses_words_that_are_not_text(hass, jarvis, orchestrator):
    from custom_components.jarvis.client import OrchestratorError

    with pytest.raises(OrchestratorError) as caught:
        await jarvis.runtime_data.converse(
            "caf\udce9", session_id="s", room=None, satellite_id=None, language=None
        )
    assert caught.value.reason == "invalid_request" and orchestrator.requests == []


async def test_a_room_the_orchestrator_would_refuse_is_left_out(hass, jarvis, orchestrator):
    answer = await jarvis.runtime_data.converse(
        "hello", session_id="s", room="r" * 101, satellite_id="caf\udce9", language="en"
    )
    assert answer.reply == "Answer 1 to: hello"
    assert orchestrator.requests == [{"text": "hello", "session_id": "s", "language": "en"}]


@pytest.mark.parametrize("flag", ["true", 1, "yes", None])
async def test_only_a_plain_yes_keeps_the_microphone_open(hass, jarvis, orchestrator, flag):
    orchestrator.answer = {"reply": "Which lamp?", "session_id": "s", "continue_listening": flag}
    result = await say(hass, "turn on the lamp")
    assert speech(result) == "Which lamp?" and result.continue_conversation is False


async def test_a_redirect_is_not_followed(hass, jarvis, orchestrator):
    orchestrator.status = 307
    orchestrator.raw = b""
    orchestrator.headers = {"Location": orchestrator.url + "/elsewhere"}
    result = await say(hass, "hello")
    assert result.response.response_type.value == "error"
    assert len(orchestrator.requests) == 1
