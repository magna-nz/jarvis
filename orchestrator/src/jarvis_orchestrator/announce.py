"""Speech the orchestrator starts itself, through Home Assistant (SPEC.md, 5.4).

A reminder is spoken on the puck its request came from, with Home
Assistant's `assist_satellite.announce` action. When there is no puck to
speak through, or speaking fails, it is shown as a notification in Home
Assistant instead, so it is not lost.
"""

import logging
import re

import httpx

from .reminders import DeliveryError, Reminder
from .tools import ToolConfigError, _token_from

log = logging.getLogger(__name__)

# A puck, as Home Assistant names it. Anything else is not spoken to.
_SATELLITE = re.compile(r"assist_satellite\.[a-z0-9_]{1,200}\Z")


class HomeAssistantDelivery:
    """Delivers reminders through Home Assistant's REST API."""

    def __init__(
        self,
        url: str,
        token_file: str,
        *,
        timeout_seconds: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._token_file = token_file
        # No redirects: the token must go to this address and nowhere else.
        self._http = httpx.AsyncClient(
            base_url=url, timeout=timeout_seconds, transport=transport, follow_redirects=False
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def deliver(self, reminder: Reminder, words: str) -> str:
        satellite = reminder.satellite_id
        if satellite and _SATELLITE.match(satellite):
            try:
                await self._call(
                    "assist_satellite/announce", {"entity_id": satellite, "message": words}
                )
                return "announced"
            except DeliveryError as error:
                log.warning(
                    "reminder %d could not be spoken (%s); showing it instead", reminder.id, error
                )
        await self._call(
            "persistent_notification/create",
            {
                "title": "Jarvis reminder",
                "message": words,
                # The same reminder shown twice replaces itself.
                "notification_id": f"jarvis_reminder_{reminder.id}",
            },
        )
        return "notified"

    async def _call(self, action: str, data: dict[str, str]) -> None:
        # Read each time, so a token setup has replaced is picked up.
        try:
            token = _token_from(self._token_file)
        except ToolConfigError:
            raise DeliveryError("the token in HA_TOKEN_FILE cannot be read") from None
        # Nothing below repeats what Home Assistant answered or the error
        # itself: either can carry the request, and the request has the token.
        status = None
        problem = None
        try:
            response = await self._http.post(
                f"/api/services/{action}",
                json=data,
                headers={"Authorization": f"Bearer {token}"},
            )
            status = response.status_code
        except httpx.TimeoutException:
            problem = "Home Assistant did not answer in time"
        except httpx.HTTPError:
            problem = "Home Assistant could not be reached"
        if problem is not None:
            raise DeliveryError(problem)
        if status == 401:
            raise DeliveryError("Home Assistant refused the token")
        if not 200 <= status < 300:
            raise DeliveryError(f"Home Assistant answered {status} to {action}")
