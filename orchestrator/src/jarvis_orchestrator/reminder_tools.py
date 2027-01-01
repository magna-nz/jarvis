"""The reminders tool server: `jarvis-tool-reminders`.

An MCP server, spoken to over stdin and stdout, that gives the LLM three
tools: set a reminder, list them, cancel one. It keeps nothing itself. The
orchestrator owns the reminders (SPEC.md, 6.3), and this calls its HTTP
interface at JARVIS_URL.

The LLM passes the time as the person said it; `when.py` works out the
moment. Every answer says the time back in words, so a wrong one is heard.
"""

import os
import re
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Annotated

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from .reminders import clock_time
from .when import WhenError, minutes_from_now, resolve

DEFAULT_URL = "http://127.0.0.1:8700"
# Missed reminders are mentioned when listing for this long.
_MENTION_MISSED_SECONDS = 3 * 24 * 3600.0
_LIST_AT_MOST = 10

CREATE = """\
Set a reminder: Jarvis will say it aloud at the time. Use for "remind me ...".
Never make up a time. If the person did not say when, call this with text only and \
leave time, day and in_minutes out: you will be told what to ask them.
text: what to be reminded of, in the person's words, without the time: "ring Mum".
Give the time exactly as the person said it. Do not convert it or work anything out.
time: the time of day as said: "6", "6:30", "half past six", "6pm", "18:30", "noon". \
Add "am" or "pm" only if the person said morning, afternoon, evening, night, am or pm: \
for "at six" pass "6", never "6am" or "6pm". The right one is chosen for you.
day: only if the person named a day: "today", "tonight", "tomorrow", "Friday", or a \
date like "2027-01-31". Leave it out otherwise.
in_minutes: only for "in 20 minutes" or "in two hours": the number of minutes from \
now. Leave time and day out when you use it."""
LIST = "List the reminders that are waiting, and any that were missed recently."
CANCEL = """\
Cancel a reminder that is waiting. about: a few words of what it is for, as the \
person said them: "ring Mum". Use "all" to cancel every one."""


def build_server(
    url: str = DEFAULT_URL,
    *,
    now: Callable[[], datetime] = datetime.now,
    transport: httpx.AsyncBaseTransport | None = None,
) -> MCPServer:
    server = MCPServer("reminders", log_level="ERROR")

    async def orchestrator(method: str, path: str, **kwargs) -> httpx.Response:
        # trust_env off: this is a call to our own service, never through a proxy.
        try:
            async with httpx.AsyncClient(
                base_url=url, timeout=5, transport=transport, trust_env=False
            ) as http:
                return await http.request(method, path, **kwargs)
        except httpx.HTTPError:
            raise ToolError("the reminders could not be reached") from None

    async def listed(state: str) -> list[dict]:
        response = await orchestrator("GET", "/v1/reminders", params={"state": state})
        try:
            found = response.json()["reminders"] if response.status_code == 200 else None
        except (ValueError, KeyError, TypeError):
            found = None
        if not isinstance(found, list):
            raise ToolError("the reminders could not be read")
        return found

    def at(reminder: dict) -> str:
        try:
            due = datetime.fromisoformat(reminder["due"]).timestamp()
        except (KeyError, TypeError, ValueError):
            raise ToolError("the reminders could not be read") from None
        return clock_time(due, now().timestamp())

    def said(reminder: dict) -> str:
        return f"{reminder.get('text', '')}, at {at(reminder)}"

    @server.tool(description=CREATE)
    async def create(
        text: str,
        time: str = "",
        day: str = "",
        # Strict: "true" is not one minute.
        in_minutes: Annotated[int, Field(strict=True)] = 0,
        room: str = "",
    ) -> str:
        try:
            moment = resolve(now(), time_said=time, day_said=day, in_minutes=in_minutes)
            if in_minutes:
                # So long from this instant, whatever the clock does meanwhile.
                due = now().astimezone() + timedelta(minutes=minutes_from_now(in_minutes))
            else:
                due = moment.astimezone()
        except WhenError as error:
            raise ToolError(str(error)) from None
        body = {"text": _what(text), "due": due.isoformat()}
        if room:
            body["room"] = room
        response = await orchestrator("POST", "/v1/reminders", json=body)
        if response.status_code == 422:
            raise ToolError(_message(response, "the reminder could not be set"))
        try:
            made = response.json() if response.status_code == 201 else None
            words = made["text"]
        except (ValueError, KeyError, TypeError):
            raise ToolError("the reminder could not be set") from None
        return f"Reminder set for {at(made)}: {words}."

    @server.tool(name="list", description=LIST)
    async def list_reminders() -> str:
        reminders = await listed("pending")
        parts = []
        if not reminders:
            parts.append("No reminders are waiting.")
        else:
            count = "1 reminder is" if len(reminders) == 1 else f"{len(reminders)} reminders are"
            shown = "; ".join(said(r) for r in reminders[:_LIST_AT_MOST])
            more = len(reminders) - _LIST_AT_MOST
            parts.append(f"{count} waiting: {shown}{f'; and {more} more' if more > 0 else ''}.")
        since = now().timestamp() - _MENTION_MISSED_SECONDS
        try:
            missed = [
                r
                for r in await listed("missed")
                if datetime.fromisoformat(r["due"]).timestamp() >= since
            ]
        except (ToolError, KeyError, TypeError, ValueError):
            # What is waiting was read; that is still worth saying.
            missed = []
        if missed:
            parts.append(
                "Missed while Jarvis was off: "
                + "; ".join(said(r) for r in missed[-_LIST_AT_MOST:])
                + "."
            )
        return " ".join(parts)

    @server.tool(description=CANCEL)
    async def cancel(about: str) -> str:
        reminders = await listed("pending")
        if not reminders:
            raise ToolError("no reminders are waiting, so there is nothing to cancel")
        if _means_all(about):
            chosen = reminders
        else:
            # Words like "the" and "reminder" say nothing about which one.
            wanted = set(re.findall(r"[^\W_]+", about.lower())) - _FILLER
            chosen = [r for r in reminders if wanted and _all_in(wanted, _words(r.get("text", "")))]
            if len(chosen) != 1:
                # Unclear which: nothing is cancelled.
                listing = "; ".join(said(r) for r in reminders[:_LIST_AT_MOST])
                problem = "more than one reminder matches" if chosen else "no reminder matches"
                raise ToolError(
                    f"nothing was cancelled, because {problem} {about[:60]!r}. Waiting: {listing}"
                )
        cancelled, failed = [], 0
        for reminder in chosen:
            response = await orchestrator("DELETE", f"/v1/reminders/{int(reminder['id'])}")
            if response.status_code == 200:
                cancelled.append(reminder)
            else:
                failed += 1
        if not cancelled:
            raise ToolError("the reminder could not be cancelled")
        done = "Cancelled: " + "; ".join(said(r) for r in cancelled) + "."
        return done if not failed else f"{done} But {failed} could not be cancelled."

    return server


_FILLER = {"the", "a", "an", "to", "my", "me", "for", "about", "that", "reminder", "of"}


def _words(text: str) -> set[str]:
    words = set(re.findall(r"[^\W_]+", text.lower()))
    return words - _FILLER or words


def _means_all(about: str) -> bool:
    """Only when it says so: "all", "every one", "all of my reminders"."""
    words = set(re.findall(r"[^\W_]+", about.lower()))
    return bool(words & {"all", "every"}) and words <= _FILLER | {
        "all", "every", "one", "reminders", "them", "ones",
    }  # fmt: skip


def _all_in(wanted: set[str], words: set[str]) -> bool:
    """Every word asked for is in the reminder: the same word, or the same
    word with another ending ("feeding" for "feed", "bins" for "bin")."""
    return all(any(_same_word(want, word) for word in words) for want in wanted)


_ENDINGS = ("s", "es", "ed", "ing")


def _same_word(a: str, b: str) -> bool:
    if a == b:
        return True
    short, long = sorted((a, b), key=len)
    # Short words are matched exactly: "car" is not "card" or "caring".
    if len(short) < 4:
        return False
    # "feed" and "feeding"; "ring" and "rings"; "bake" and "baking".
    return any(long in (short + end, short.removesuffix("e") + end) for end in _ENDINGS)


def _what(text: str) -> str:
    """The words to say, without the "remind me to" a model may leave on."""
    text = " ".join(text.split())
    return re.sub(r"^(remind(er)? (me )?)?(to |that |about )?", "", text, count=1, flags=re.I)


def _message(response: httpx.Response, otherwise: str) -> str:
    try:
        message = response.json().get("message")
    except (ValueError, AttributeError):
        message = None
    return message if isinstance(message, str) and message else otherwise


def main() -> None:
    url = os.environ.get("JARVIS_URL", "").strip() or DEFAULT_URL
    build_server(url).run("stdio")


if __name__ == "__main__":
    main()
