"""The setup screen: where the orchestrator is."""

from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult

from .client import JarvisClient, OrchestratorError, clean_url, new_session
from .const import CONF_URL, DEFAULT_URL, DOMAIN


class JarvisConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def _check(self, given: str) -> tuple[str | None, str | None]:
        """Returns the address in its stored form, or the key of what is wrong."""
        try:
            url = clean_url(given)
        except ValueError:
            return None, "invalid_url"
        session = new_session(self.hass, for_entry=False)
        try:
            await JarvisClient(session, url).healthy()
        except ValueError:
            return None, "invalid_url"
        except OrchestratorError as error:
            return None, "not_jarvis" if error.reason == "not_jarvis" else "cannot_connect"
        finally:
            session.detach()
        return url, None

    def _form(self, step: str, given: str, errors: dict[str, str]) -> ConfigFlowResult:
        schema = vol.Schema({vol.Required(CONF_URL, default=given): str})
        return self.async_show_form(step_id=step, data_schema=schema, errors=errors)

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is None:
            return self._form("user", DEFAULT_URL, {})
        url, problem = await self._check(user_input[CONF_URL])
        if url is None:
            return self._form("user", user_input[CONF_URL], {"base": problem})
        return self.async_create_entry(title="Jarvis", data={CONF_URL: url})

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self._get_reconfigure_entry()
        if user_input is None:
            return self._form("reconfigure", entry.data[CONF_URL], {})
        url, problem = await self._check(user_input[CONF_URL])
        if url is None:
            return self._form("reconfigure", user_input[CONF_URL], {"base": problem})
        # Given the address it already has, the agent is left running: a
        # reload would drop whatever was being said at that moment.
        return self.async_update_reload_and_abort(
            entry, data={CONF_URL: url}, reload_even_if_entry_is_unchanged=False
        )
