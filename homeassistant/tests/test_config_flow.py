"""The setup screen."""

import pytest
from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.jarvis.client import clean_url
from custom_components.jarvis.const import CONF_URL, DEFAULT_URL, DOMAIN

from .conftest import FakeOrchestrator, serving


async def start(hass: HomeAssistant) -> str:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "user"
    assert result["errors"] == {}
    return result["flow_id"]


async def test_the_form_offers_the_address_used_in_the_compose_stack(hass):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    (field,) = result["data_schema"].schema
    assert field == CONF_URL and field.default() == DEFAULT_URL


async def test_an_orchestrator_that_answers_is_accepted(hass, orchestrator: FakeOrchestrator):
    flow = await start(hass)
    result = await hass.config_entries.flow.async_configure(
        flow, {CONF_URL: f"  {orchestrator.url}/  "}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Jarvis"
    assert result["data"] == {CONF_URL: orchestrator.url}  # tidied: no spaces, no slash
    await hass.async_block_till_done()
    assert hass.states.get("conversation.jarvis") is not None


@pytest.mark.parametrize(
    "address",
    [
        "orchestrator.internal:8700",
        "ftp://host",
        "http://",
        "http://user:secret@host:8700",
        "http://host:8700/?key=secret",
        "http://host:8700/#x",
        "not an address",
        "",
    ],
)
async def test_an_address_that_cannot_be_right_is_refused_without_being_tried(hass, address):
    flow = await start(hass)
    result = await hass.config_entries.flow.async_configure(flow, {CONF_URL: address})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_url"}


async def test_nothing_at_the_address_says_so_and_lets_you_try_again(
    hass, orchestrator: FakeOrchestrator
):
    flow = await start(hass)
    result = await hass.config_entries.flow.async_configure(flow, {CONF_URL: "http://127.0.0.1:9"})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}
    result = await hass.config_entries.flow.async_configure(flow, {CONF_URL: orchestrator.url})
    assert result["type"] is FlowResultType.CREATE_ENTRY


@pytest.mark.parametrize(
    ("status", "health"),
    [(200, {"status": "starting"}), (200, ["ok"]), (404, {"error": "not_found"}), (500, {})],
)
async def test_something_else_at_the_address_is_not_taken_for_jarvis(
    hass, orchestrator: FakeOrchestrator, status, health
):
    orchestrator.health_status, orchestrator.health = status, health
    flow = await start(hass)
    result = await hass.config_entries.flow.async_configure(flow, {CONF_URL: orchestrator.url})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "not_jarvis"}


async def test_it_can_only_be_set_up_once(hass, jarvis):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "single_instance_allowed"


async def test_the_address_can_be_changed_later(hass, jarvis: MockConfigEntry, orchestrator):
    result = await jarvis.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "reconfigure"

    refused = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: "http://127.0.0.1:9"}
    )
    assert refused["errors"] == {"base": "cannot_connect"}
    assert jarvis.data[CONF_URL] == orchestrator.url  # unchanged by a failed try

    async with serving() as second:
        changed = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_URL: second.url}
        )
        assert changed["type"] is FlowResultType.ABORT
        assert changed["reason"] == "reconfigure_successful"
        await hass.async_block_till_done()
        assert jarvis.data[CONF_URL] == second.url
        # Reloaded, so what is said next goes to the new address.
        from homeassistant.components import conversation
        from homeassistant.core import Context

        await conversation.async_converse(
            hass, "hello", None, Context(), agent_id="conversation.jarvis"
        )
        assert len(second.requests) == 1 and orchestrator.requests == []


async def test_it_starts_even_when_the_orchestrator_is_down(hass):
    """Home Assistant may start first. The agent says so aloud if asked."""
    from homeassistant.setup import async_setup_component

    assert await async_setup_component(hass, "conversation", {})
    entry = MockConfigEntry(domain=DOMAIN, title="Jarvis", data={CONF_URL: "http://127.0.0.1:9"})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("conversation.jarvis") is not None


@pytest.mark.parametrize(
    ("given", "kept"),
    [
        ("http://host:8700", "http://host:8700"),
        ("http://host:8700/", "http://host:8700"),
        ("https://jarvis.example/base/", "https://jarvis.example/base"),
        ("  http://[::1]:8700  ", "http://[::1]:8700"),
    ],
)
def test_addresses_are_kept_in_one_form(given, kept):
    assert clean_url(given) == kept


def test_the_translations_match_the_strings():
    import json
    from pathlib import Path

    folder = Path(__file__).parents[1] / "custom_components" / "jarvis"
    strings = json.loads((folder / "strings.json").read_text())
    assert json.loads((folder / "translations" / "en.json").read_text()) == strings
    assert set(strings["config"]["error"]) == {"invalid_url", "cannot_connect", "not_jarvis"}
