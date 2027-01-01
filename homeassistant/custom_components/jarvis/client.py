"""Talks to the Jarvis orchestrator (SPEC.md, 5.1).

One request per utterance: the words, the room they came from and a session
id go out, and the words to say come back.
"""

import hashlib
import json
from dataclasses import dataclass
from typing import Any

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from yarl import URL

from .const import (
    HEALTH_TIMEOUT_SECONDS,
    MAX_ANSWER_BYTES,
    MAX_SESSION_ID_CHARS,
    REQUEST_TIMEOUT_SECONDS,
    SERVICE_NAME,
)


class OrchestratorError(Exception):
    """The orchestrator gave no answer. `reason` is one short word for it."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


# What is said aloud for each reason. Short, and no jargon: it is heard in a
# kitchen, not read in a log.
SPOKEN = {
    "unreachable": "Sorry, I can't reach my brain right now.",
    "timeout": "Sorry, that took too long. Try again.",
    "busy": "Sorry, I'm busy right now. Try again in a moment.",
    "llm_unavailable": "Sorry, I can't think right now. Try again in a moment.",
    "llm_failed": "Sorry, something went wrong. Try again.",
    "invalid_request": "Sorry, I couldn't make sense of that.",
    "text_too_long": "Sorry, that was too long for me.",
}
SPOKEN_OTHERWISE = "Sorry, something went wrong."


def spoken(error: OrchestratorError) -> str:
    return SPOKEN.get(error.reason, SPOKEN_OTHERWISE)


@dataclass(frozen=True)
class Answer:
    reply: str
    continue_listening: bool


def clean_url(given: str) -> str:
    """The orchestrator's address in one form. Raises ValueError if it is not
    a plain http or https address."""
    text = given.strip()
    try:
        url = URL(text)
    except (ValueError, TypeError) as error:
        raise ValueError("not an address") from error
    if url.scheme not in ("http", "https") or not url.host:
        raise ValueError("not an http or https address")
    if url.user or url.password or url.query_string or url.fragment:
        raise ValueError("an address with a user name, query or fragment")
    kept = str(url).rstrip("/")
    # Both as given and as kept: an escaped mark is written out plainly in
    # the kept form, and the kept form is what gets read back later.
    if any(mark in text or mark in kept for mark in "?#@"):
        raise ValueError("an address with a user name, query or fragment")
    # The kept form must read back as itself, since it is read back every
    # time the agent starts. An address with a stray space or an odd host
    # does not, and is not an address anyone meant.
    try:
        again = str(URL(kept)).rstrip("/")
    except (ValueError, TypeError) as error:
        raise ValueError("not an address") from error
    if again != kept or kept != kept.strip():
        raise ValueError("not a plain address")
    return kept


def new_session(hass: HomeAssistant, *, for_entry: bool) -> aiohttp.ClientSession:
    """A session of the agent's own, which keeps no cookies. It shares Home
    Assistant's connections.

    Made while an entry is being set up, Home Assistant lets go of it when
    the entry is unloaded. Otherwise whoever made it calls close().
    """
    return async_create_clientsession(
        hass, auto_cleanup=for_entry, cookie_jar=aiohttp.DummyCookieJar()
    )


MADE_SESSION_PREFIX = "ha-"


def is_text(value: str) -> bool:
    """Whether a string can be sent on. Half of a character pair cannot: JSON
    can carry one, and Home Assistant fails on it further along."""
    try:
        value.encode("utf-8")
    except UnicodeError:
        return False
    return True


def session_for(conversation_id: str) -> str:
    """The orchestrator's session for one Home Assistant conversation.

    It is Home Assistant's own id whenever the orchestrator would keep that.
    An id it would not keep (blank, too long, not text) is swapped for a
    fixed name made from it, so the conversation still has one session. So
    is an id that already looks like one of those names, so that it cannot
    be taken for another conversation's.
    """
    if (
        conversation_id.strip()
        and not conversation_id.startswith(MADE_SESSION_PREFIX)
        and len(conversation_id) <= MAX_SESSION_ID_CHARS
        and is_text(conversation_id)
    ):
        return conversation_id
    digest = hashlib.sha256(conversation_id.encode("utf-8", "surrogatepass")).hexdigest()
    return f"{MADE_SESSION_PREFIX}{digest[:40]}"


class JarvisClient:
    def __init__(self, session: aiohttp.ClientSession, url: str) -> None:
        self._session = session
        self.url = clean_url(url)

    async def healthy(self) -> None:
        """Returns if a Jarvis orchestrator answers at the address. Raises
        OrchestratorError("unreachable") or ("not_jarvis") otherwise."""
        status, answer = await self._request("GET", "/healthz", None, HEALTH_TIMEOUT_SECONDS)
        if (
            status != 200
            or not isinstance(answer, dict)
            or answer.get("status") != "ok"
            or answer.get("service") != SERVICE_NAME
        ):
            raise OrchestratorError("not_jarvis", f"HTTP {status}")

    def close(self) -> None:
        # Home Assistant owns the connections; the session only lets go.
        self._session.detach()

    async def converse(
        self,
        text: str,
        *,
        session_id: str | None,
        room: str | None,
        satellite_id: str | None,
        language: str | None,
    ) -> Answer:
        if not is_text(text):
            raise OrchestratorError("invalid_request", "what was said is not text")
        body: dict[str, Any] = {"text": text}
        # Each with the most the orchestrator takes. One it would refuse is
        # left out, so that an odd room name does not cost the whole answer.
        for name, value, most in (
            ("session_id", session_id, MAX_SESSION_ID_CHARS),
            ("room", room, 100),
            ("satellite_id", satellite_id, 200),
            ("language", language, 20),
        ):
            if value and is_text(value) and len(value) <= most:
                body[name] = value
        status, answer = await self._request("POST", "/v1/converse", body, REQUEST_TIMEOUT_SECONDS)
        if status != 200:
            code = answer.get("error") if isinstance(answer, dict) else None
            reason = code if isinstance(code, str) and code in SPOKEN else "refused"
            raise OrchestratorError(reason, f"HTTP {status}")
        reply = answer.get("reply") if isinstance(answer, dict) else None
        if not isinstance(reply, str) or not reply.strip():
            raise OrchestratorError("no_reply", "the answer had no reply in it")
        if not is_text(reply):
            raise OrchestratorError("no_reply", "the reply was not text")
        return Answer(
            reply=reply.strip(), continue_listening=answer.get("continue_listening") is True
        )

    async def _request(
        self, method: str, path: str, body: dict[str, Any] | None, seconds: float
    ) -> tuple[int, Any]:
        """Returns the status and the decoded answer, or None if it was not JSON."""
        try:
            async with self._session.request(
                method,
                self.url + path,
                json=body,
                timeout=aiohttp.ClientTimeout(total=seconds),
                allow_redirects=False,
            ) as response:
                # To the end, or to the limit: one read returns only what
                # has arrived so far.
                raw = bytearray()
                async for piece in response.content.iter_chunked(64 * 1024):
                    raw += piece
                    if len(raw) > MAX_ANSWER_BYTES:
                        break
                status = response.status
        except TimeoutError as error:
            raise OrchestratorError("timeout", f"no answer within {seconds:g} s") from error
        except (aiohttp.ClientError, OSError) as error:
            # The kind of failure only: the text of some of these carries the
            # address, or what was sent.
            raise OrchestratorError("unreachable", type(error).__name__) from error
        except Exception as error:
            # Anything else, so that nothing but a cancellation leaves here.
            raise OrchestratorError("failed", type(error).__name__) from None
        if len(raw) > MAX_ANSWER_BYTES:
            raise OrchestratorError("no_reply", "the answer was far too large")
        try:
            return status, json.loads(raw)
        except ValueError, RecursionError:
            return status, None
