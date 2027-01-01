"""The Jarvis integration: a conversation agent that hands what was said to
the Jarvis orchestrator and says what comes back.

It is deliberately thin. It knows nothing about the LLM, tools or devices:
it forwards the words with the room they came from, and speaks the reply.
"""

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .client import JarvisClient
from .const import CONF_URL

PLATFORMS = [Platform.CONVERSATION]

type JarvisConfigEntry = ConfigEntry[JarvisClient]


async def async_setup_entry(hass: HomeAssistant, entry: JarvisConfigEntry) -> bool:
    # The orchestrator is not asked whether it is there. If it is down now it
    # may be up by the time someone speaks, and if it is still down then, the
    # agent says so aloud.
    entry.runtime_data = JarvisClient(async_get_clientsession(hass), entry.data[CONF_URL])
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: JarvisConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
