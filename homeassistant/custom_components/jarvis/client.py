"""Talks to the Jarvis orchestrator (SPEC.md, 5.1).

One request per utterance: the words, the room they came from and a session
id go out, and the words to say come back.
"""

import json
from dataclasses import dataclass
from typing import Any

import aiohttp
from yarl import URL

from .const import HEALTH_TIMEOUT_SECONDS, MAX_ANSWER_BYTES, REQUEST_TIMEOUT_SECONDS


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
    if "?" in text or "#" in text or "@" in text:
        raise ValueError("an address with a user name, query or fragment")
    return str(url).rstrip("/")


class JarvisClient:
    def __init__(self, session: aiohttp.ClientSession, url: str) -> None:
        self._session = session
        self.url = clean_url(url)

    async def healthy(self) -> None:
        """Returns if a Jarvis orchestrator answers at the address. Raises
        OrchestratorError("unreachable") or ("not_jarvis") otherwise."""
        status, answer = await self._request("GET", "/healthz", None, HEALTH_TIMEOUT_SECONDS)
        if status != 200 or not isinstance(answer, dict) or answer.get("status") != "ok":
            raise OrchestratorError("not_jarvis", f"HTTP {status}")

    async def converse(
        self,
        text: str,
        *,
        session_id: str | None,
        room: str | None,
        satellite_id: str | None,
        language: str | None,
    ) -> Answer:
        body: dict[str, Any] = {"text": text}
        for name, value in (
            ("session_id", session_id),
            ("room", room),
            ("satellite_id", satellite_id),
            ("language", language),
        ):
            if value:
                body[name] = value
        status, answer = await self._request("POST", "/v1/converse", body, REQUEST_TIMEOUT_SECONDS)
        if status != 200:
            code = answer.get("error") if isinstance(answer, dict) else None
            reason = code if isinstance(code, str) and code in SPOKEN else "refused"
            raise OrchestratorError(reason, f"HTTP {status}")
        reply = answer.get("reply") if isinstance(answer, dict) else None
        if not isinstance(reply, str) or not reply.strip():
            raise OrchestratorError("no_reply", "the answer had no reply in it")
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
                raw = await response.content.read(MAX_ANSWER_BYTES + 1)
                status = response.status
        except TimeoutError as error:
            raise OrchestratorError("timeout", f"no answer within {seconds:g} s") from error
        except (aiohttp.ClientError, OSError, ValueError) as error:
            # The kind of failure only: the text of some of these carries the
            # address, which the log has no need of twice.
            raise OrchestratorError("unreachable", type(error).__name__) from error
        if len(raw) > MAX_ANSWER_BYTES:
            raise OrchestratorError("no_reply", "the answer was far too large")
        try:
            return status, json.loads(raw)
        except ValueError, RecursionError:
            return status, None
