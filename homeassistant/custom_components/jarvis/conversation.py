"""The conversation agent: what was said goes to the orchestrator, and what
it answers is spoken."""

import logging
from typing import Literal

from homeassistant.components import conversation
from homeassistant.const import MATCH_ALL
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import intent
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import JarvisConfigEntry
from .client import SPOKEN_OTHERWISE, OrchestratorError, session_for, spoken
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: JarvisConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities([JarvisConversationEntity(entry)])


def room_of(hass: HomeAssistant, satellite_id: str | None, device_id: str | None) -> str | None:
    """The name of the area a request came from, or None if it has none.

    A puck is a satellite entity on a device; either may have been put in an
    area. Something typed into the Assist box comes from no device at all.
    """
    area_id: str | None = None
    if satellite_id and (entity := er.async_get(hass).async_get(satellite_id)) is not None:
        area_id = entity.area_id
        device_id = entity.device_id or device_id
    if area_id is None and device_id:
        device = dr.async_get(hass).async_get(device_id)
        if device is not None:
            area_id = device.area_id
    if area_id is None:
        return None
    area = ar.async_get(hass).async_get_area(area_id)
    return area.name if area is not None else None


class JarvisConversationEntity(
    conversation.ConversationEntity, conversation.AbstractConversationAgent
):
    """Jarvis, as a conversation agent that can be chosen in a voice pipeline."""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_supports_streaming = False

    def __init__(self, entry: JarvisConfigEntry) -> None:
        self.entry = entry
        self._attr_unique_id = entry.entry_id
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
            manufacturer="Jarvis",
            model="Orchestrator",
            entry_type=DeviceEntryType.SERVICE,
        )

    @property
    def supported_languages(self) -> list[str] | Literal["*"]:
        # The orchestrator answers in the language it is spoken to.
        return MATCH_ALL

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        conversation.async_set_agent(self.hass, self.entry, self)

    async def async_will_remove_from_hass(self) -> None:
        conversation.async_unset_agent(self.hass, self.entry)
        await super().async_will_remove_from_hass()

    async def _async_handle_message(
        self,
        user_input: conversation.ConversationInput,
        chat_log: conversation.ChatLog,
    ) -> conversation.ConversationResult:
        response = intent.IntentResponse(language=user_input.language)
        keep_listening = False
        try:
            answer = await self.entry.runtime_data.converse(
                user_input.text,
                # Home Assistant's id for the conversation is the session:
                # the orchestrator keeps the history under it.
                session_id=session_for(chat_log.conversation_id),
                room=room_of(self.hass, user_input.satellite_id, user_input.device_id),
                satellite_id=user_input.satellite_id,
                language=user_input.language,
            )
        except OrchestratorError as error:
            # Said aloud, so someone across the room knows it did not work.
            _LOGGER.warning("No answer from the Jarvis orchestrator: %s", error)
            said = spoken(error)
            response.async_set_error(intent.IntentResponseErrorCode.UNKNOWN, said)
        except Exception as error:  # noqa: BLE001
            # Whatever it was, Assist gets an answer. The kind only: the text
            # may hold what was said.
            _LOGGER.warning("The Jarvis agent failed: %s", type(error).__name__)
            said = SPOKEN_OTHERWISE
            response.async_set_error(intent.IntentResponseErrorCode.UNKNOWN, said)
        else:
            said = answer.reply
            keep_listening = answer.continue_listening
            response.async_set_speech(said)
        chat_log.async_add_assistant_content_without_tools(
            conversation.AssistantContent(agent_id=user_input.agent_id, content=said)
        )
        return conversation.ConversationResult(
            response=response,
            conversation_id=chat_log.conversation_id,
            continue_conversation=keep_listening,
        )
