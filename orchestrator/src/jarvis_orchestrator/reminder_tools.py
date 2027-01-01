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
from datetime import datetime

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .reminders import clock_time
from .when import WhenError, resolve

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

    async def waiting() -> list[dict]:
        response = await orchestrator("GET", "/v1/reminders")
        if response.status_code != 200:
            raise ToolError("the reminders could not be read")
        return response.json()["reminders"]

    def said(reminder: dict) -> str:
        due = datetime.fromisoformat(reminder["due"]).timestamp()
        return f"{reminder['text']}, at {clock_time(due, now().timestamp())}"

    @server.tool(description=CREATE)
    async def create(
        text: str, time: str = "", day: str = "", in_minutes: int = 0, room: str = ""
    ) -> str:
        try:
            moment = resolve(now(), time_said=time, day_said=day, in_minutes=in_minutes)
        except WhenError as error:
            raise ToolError(str(error)) from None
        body = {"text": _what(text), "due": moment.astimezone().isoformat()}
        if room:
            body["room"] = room
        response = await orchestrator("POST", "/v1/reminders", json=body)
        if response.status_code == 422:
            raise ToolError(_message(response, "the reminder could not be set"))
        if response.status_code != 201:
            raise ToolError("the reminder could not be set")
        made = response.json()
        return f"Reminder set for {said(made).split(', at ', 1)[1]}: {made['text']}."

    @server.tool(name="list", description=LIST)
    async def list_reminders() -> str:
        reminders = await waiting()
        parts = []
        if not reminders:
            parts.append("No reminders are waiting.")
        else:
            count = "1 reminder is" if len(reminders) == 1 else f"{len(reminders)} reminders are"
            shown = "; ".join(said(r) for r in reminders[:_LIST_AT_MOST])
            more = len(reminders) - _LIST_AT_MOST
            parts.append(f"{count} waiting: {shown}{f'; and {more} more' if more > 0 else ''}.")
        response = await orchestrator("GET", "/v1/reminders", params={"state": "missed"})
        if response.status_code == 200:
            since = now().timestamp() - _MENTION_MISSED_SECONDS
            missed = [
                r
                for r in response.json()["reminders"]
                if datetime.fromisoformat(r["due"]).timestamp() >= since
            ]
            if missed:
                parts.append(
                    "Missed while Jarvis was off: "
                    + "; ".join(said(r) for r in missed[-_LIST_AT_MOST:])
                    + "."
                )
        return " ".join(parts)

    @server.tool(description=CANCEL)
    async def cancel(about: str) -> str:
        reminders = await waiting()
        if not reminders:
            raise ToolError("no reminders are waiting, so there is nothing to cancel")
        wanted = _words(about)
        if wanted <= {"all", "every", "everything", "reminders", "reminder", "them"} and wanted:
            chosen = reminders
        else:
            chosen = [r for r in reminders if wanted and wanted <= _words(r["text"])]
            if not chosen:
                # Not every word: the one that shares the most, if only one does.
                scores = [(len(wanted & _words(r["text"])), r) for r in reminders]
                best = max(score for score, _ in scores)
                chosen = [r for score, r in scores if score == best and best > 0]
            if len(chosen) != 1:
                listed = "; ".join(said(r) for r in reminders[:_LIST_AT_MOST])
                problem = "more than one reminder matches" if chosen else "no reminder matches"
                raise ToolError(f"{problem} {about!r}. Waiting: {listed}")
        cancelled = []
        for reminder in chosen:
            response = await orchestrator("DELETE", f"/v1/reminders/{int(reminder['id'])}")
            if response.status_code == 200:
                cancelled.append(reminder)
        if not cancelled:
            raise ToolError("the reminder could not be cancelled")
        return "Cancelled: " + "; ".join(said(r) for r in cancelled) + "."

    return server


_FILLER = {"the", "a", "an", "to", "my", "me", "for", "about", "one", "that", "reminder", "of"}


def _words(text: str) -> set[str]:
    words = set(re.findall(r"[^\W_]+", text.lower()))
    return words - _FILLER or words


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
