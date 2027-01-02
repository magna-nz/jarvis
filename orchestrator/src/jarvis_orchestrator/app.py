"""The HTTP service: POST /v1/converse (SPEC.md, section 5.1)."""

import asyncio
import contextlib
import logging
import os
import re
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Literal

import httpx
from fastapi import FastAPI, Request
from fastapi import Path as PathParam
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator
from starlette.exceptions import HTTPException as StarletteHTTPException

from .announce import HomeAssistantDelivery
from .config import Settings
from .devices import Devices
from .llm import LLM, LLMError, LLMUnavailable, OpenAICompatibleLLM
from .reminders import (
    Deliverer,
    LogOnly,
    Reminder,
    ReminderError,
    ReminderStore,
    Scheduler,
    utc,
)
from .sessions import SessionsFull, SessionStore
from .tools import ServerConfig, Toolbox, Tools, load_server_configs
from .turn import CallerGone, Orchestrator

log = logging.getLogger(__name__)


class ConverseRequest(BaseModel):
    # Home Assistant may send fields a later version understands.
    model_config = ConfigDict(extra="ignore")

    text: str
    session_id: str | None = Field(default=None, max_length=128)
    satellite_id: str | None = Field(default=None, max_length=200)
    room: str | None = Field(default=None, max_length=100)
    language: str = Field(default="en", max_length=20)

    @field_validator("text", "session_id", "satellite_id", "room", "language")
    @classmethod
    def _is_text(cls, value: str | None) -> str | None:
        # JSON can carry half of a surrogate pair, which is not text: it
        # cannot be sent to the LLM or back to the caller.
        if value is not None:
            try:
                value.encode("utf-8")
            except UnicodeEncodeError:
                raise ValueError("must be valid text") from None
        return value

    @field_validator("text")
    @classmethod
    def _text_is_said(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be empty")
        return value

    @field_validator("session_id")
    @classmethod
    def _blank_session_is_absent(cls, value: str | None) -> str | None:
        # Not trimmed: an id belongs to the caller and is matched exactly.
        return value if value and value.strip() else None

    @field_validator("satellite_id", "room")
    @classmethod
    def _blank_is_absent(cls, value: str | None) -> str | None:
        value = value.strip() if value else None
        return value or None


class ResponseTimings(BaseModel):
    """Where the time went, in milliseconds. The log line has the detail."""

    total_ms: int
    llm_ms: int
    tool_ms: int


class ConverseResponse(BaseModel):
    reply: str
    session_id: str
    continue_listening: bool
    timings: ResponseTimings


class ReminderRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    text: str = Field(max_length=2000)
    # The moment, with its offset from UTC: "2027-01-04T18:00:00+13:00".
    due: AwareDatetime
    room: str | None = Field(default=None, max_length=100)
    satellite_id: str | None = Field(default=None, max_length=200)

    @field_validator("text", "room", "satellite_id")
    @classmethod
    def _is_text(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                value.encode("utf-8")
            except UnicodeEncodeError:
                raise ValueError("must be valid text") from None
        return value

    @field_validator("room", "satellite_id")
    @classmethod
    def _blank_is_absent(cls, value: str | None) -> str | None:
        value = value.strip() if value else None
        return value or None


class ReminderResponse(BaseModel):
    id: int
    text: str
    due: datetime
    room: str | None
    state: str
    # How it was delivered: "announced", "notified" or "logged".
    how: str | None
    finished: datetime | None

    @classmethod
    def of(cls, reminder: Reminder) -> "ReminderResponse":
        return cls(
            id=reminder.id,
            text=reminder.text,
            due=utc(reminder.due),
            room=reminder.room,
            state=reminder.state,
            how=reminder.how,
            finished=utc(reminder.finished) if reminder.finished is not None else None,
        )


class RemindersResponse(BaseModel):
    reminders: list[ReminderResponse]


# What Home Assistant calls a puck.
_PUCK = re.compile(r"assist_satellite\.[a-z0-9_]{1,200}\Z")
# Rooms whose puck is remembered; far more than a house has.
_MAX_ROOMS = 200


def create_app(
    settings: Settings | None = None,
    *,
    llm: LLM | None = None,
    tools: Tools | None = None,
    deliverer: Deliverer | None = None,
    now: Callable[[], datetime] = datetime.now,
    clock: Callable[[], float] = time.time,
) -> FastAPI:
    """Builds the service. Tests pass their own LLM; otherwise one is made
    from the settings and closed when the service stops."""
    settings = settings or Settings()

    # Opened once here, like the tools file below, so a file that cannot be
    # used stops the service with a clear message before it begins to listen.
    ReminderStore(settings.reminders_file).close()

    # Read here, not at startup, so a mistake in the file stops the service
    # with a clear message before it begins to listen.
    toolbox: Toolbox | None = None
    # Home Assistant's address and token file, for speaking reminders.
    ha_url, ha_token_file = settings.ha_url, settings.ha_token_file
    if tools is None:
        path = Path(settings.tools_config or "tools.toml")
        if settings.tools_config or path.is_file():
            configs = load_server_configs(path)
            if not ha_url:
                ha_url, ha_token_file = _home_assistant_in(configs)
            toolbox = Toolbox.from_configs(
                configs,
                own_env=_for_our_tool_servers(settings),
                call_timeout_seconds=settings.tool_timeout_seconds,
                connect_timeout_seconds=settings.tool_connect_timeout_seconds,
                retry_seconds=settings.tool_retry_seconds,
                max_result_chars=settings.max_tool_result_chars,
            )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        owned = None
        home_assistant = None
        scheduler = None
        store = None
        devices = None
        # Everything from here is inside the try, so a start that fails or is
        # cancelled part-way still closes what it opened.
        try:
            if llm is None:
                owned = OpenAICompatibleLLM(
                    settings.llm_base_url,
                    settings.llm_model,
                    api_key=settings.llm_api_key,
                    timeout_seconds=settings.llm_timeout_seconds,
                    reasoning_effort=settings.llm_reasoning_effort,
                )
            sessions = SessionStore(
                idle_seconds=settings.session_idle_seconds,
                max_exchanges=settings.session_max_exchanges,
                max_count=settings.session_max_count,
            )
            if toolbox is not None:
                await toolbox.start(wait_seconds=settings.tool_connect_timeout_seconds)
                log.info("tool servers: %s", toolbox.status() or "none")
                devices = Devices(toolbox, refresh_seconds=settings.devices_refresh_seconds)
                toolbox.devices = devices.known
                devices.start()
            app.state.orchestrator = Orchestrator(
                llm or owned,
                sessions,
                tools=tools or toolbox,
                max_tool_calls=settings.max_tool_calls_per_turn,
                turn_timeout_seconds=settings.turn_timeout_seconds,
                now=now,
            )
            if deliverer is None and ha_url:
                home_assistant = HomeAssistantDelivery(
                    ha_url,
                    ha_token_file,
                    timeout_seconds=settings.ha_timeout_seconds,
                )
            store = ReminderStore(settings.reminders_file, max_pending=settings.max_reminders)
            app.state.reminders = store
            scheduler = Scheduler(
                store,
                deliverer or home_assistant or LogOnly(),
                late_seconds=settings.reminder_late_seconds,
                retry_seconds=settings.reminder_retry_seconds,
                clock=clock,
            )
            app.state.scheduler = scheduler
            scheduler.start()
            # The host only: the address may carry a user name and password.
            log.info(
                "orchestrator ready: model=%s at %s; reminders through %s",
                settings.llm_model,
                httpx.URL(settings.llm_base_url).host,
                "Home Assistant" if ha_url else "the log only",
            )
            yield
        finally:
            if devices is not None:
                await devices.stop()
            if scheduler is not None:
                await scheduler.stop()
            if home_assistant is not None:
                await home_assistant.aclose()
            if store is not None:
                # Off the event loop: it waits for a write that is under way.
                await asyncio.to_thread(store.close)
            if toolbox is not None:
                await toolbox.aclose()
            if owned is not None:
                await owned.aclose()

    app = FastAPI(title="Jarvis orchestrator", lifespan=lifespan)
    # The puck last heard from in each room, by the room's name.
    pucks: dict[str, str] = {}

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, error: RequestValidationError) -> JSONResponse:
        # Only the field and the reason: the rejected value itself may not be
        # something JSON can carry back.
        first = error.errors()[0]
        where = ".".join(str(part) for part in first.get("loc", ()) if part != "body")
        reason = str(first.get("msg", "not valid")).removeprefix("Value error, ")
        return _error(422, "invalid_request", f"{where}: {reason}" if where else reason)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, error: StarletteHTTPException) -> JSONResponse:
        # A body that cannot be parsed at all, an unknown path, a wrong
        # method: the same shape as every other error. A body that cannot be
        # parsed is an invalid request like any other, so it is a 422 too.
        if error.status_code == 400:
            return _error(422, "invalid_request", "the body is not valid JSON")
        codes = {404: "not_found", 405: "method_not_allowed"}
        code = codes.get(error.status_code, "error")
        response = _error(error.status_code, code, str(error.detail))
        if error.headers:
            response.headers.update(error.headers)
        return response

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        """Says the service is up, and which tool servers are connected. It
        does not call the LLM."""
        return {
            "status": "ok",
            # What this is, so that a caller about to send it what is said
            # in the house can tell it from something else at the address.
            "service": "jarvis-orchestrator",
            "model": settings.llm_model,
            "tool_servers": toolbox.status() if toolbox is not None else {},
        }

    @app.post("/v1/converse", response_model=ConverseResponse)
    async def converse(body: ConverseRequest, request: Request) -> ConverseResponse | JSONResponse:
        if len(body.text) > settings.max_text_length:
            return _error(
                422, "text_too_long", f"text is longer than {settings.max_text_length} characters"
            )
        orchestrator: Orchestrator = request.app.state.orchestrator
        if body.room and body.satellite_id and _PUCK.match(body.satellite_id):
            # Where to speak in that room later: a tool is told the room, not
            # the puck, so a reminder made in this turn finds its puck here.
            pucks.pop(body.room, None)
            pucks[body.room] = body.satellite_id
            while len(pucks) > _MAX_ROOMS:
                pucks.pop(next(iter(pucks)))
        gone = asyncio.Event()
        watch = asyncio.create_task(_watch_for_leaving(request, gone))
        turn: asyncio.Task[Any] | None = None
        # Whether it was this handler that stopped the turn, for the caller.
        stopped_for_caller = False
        try:
            # Started at once, as when it was called directly: a turn takes
            # its place in the conversations in the order the requests came.
            turn = asyncio.Task(
                orchestrator.converse(
                    body.text, session_id=body.session_id, room=body.room, caller_gone=gone.is_set
                ),
                loop=asyncio.get_running_loop(),
                eager_start=True,
            )
            await asyncio.wait({turn, watch}, return_when=asyncio.FIRST_COMPLETED)
            if gone.is_set() and not turn.done():
                # Nobody is waiting for the answer: it would be saved in the
                # conversation without ever having been heard (issue #79).
                stopped_for_caller = True
                turn.cancel()
            await asyncio.wait({turn})
            if turn.cancelled():
                if not stopped_for_caller:
                    # Something else stopped it: that is passed on.
                    raise asyncio.CancelledError
                return _error(499, "caller_gone", "the caller stopped waiting")
            if gone.is_set() and turn.exception() is None:
                # The answer was saved before the caller was seen to leave.
                with contextlib.suppress(Exception):  # the answer matters more
                    log.warning(
                        "the caller gave up just as the answer was ready: it was saved to"
                        " the conversation but may not have been heard"
                    )
        except asyncio.CancelledError:
            # The service is stopping, or this request was cancelled. The
            # turn is seen to its end before this returns: it holds the
            # conversation until then.
            if turn is not None:
                turn.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await _ended(turn)
            raise
        finally:
            watch.cancel()
            await _ended(watch)
        try:
            result = turn.result()
        except CallerGone:
            # The turn saw for itself that the caller had left.
            return _error(499, "caller_gone", "the caller stopped waiting")
        except SessionsFull:
            log.warning("no room for another conversation")
            return _error(503, "busy", "too many conversations are in progress; try again")
        except LLMUnavailable as error:
            log.warning("LLM unavailable: %s", error)
            if error.detail:
                log.debug("the failure was: %s", error.detail)
            return _error(503, "llm_unavailable", str(error))
        except LLMError as error:
            log.warning("LLM failed: %s", error)
            if error.detail:
                # Only when debugging: it may repeat what the person said.
                log.debug("the LLM server said: %s", error.detail)
            return _error(502, "llm_failed", str(error))
        return ConverseResponse(
            reply=result.reply,
            session_id=result.session_id,
            continue_listening=result.continue_listening,
            timings=ResponseTimings(
                total_ms=result.timings.total_ms,
                llm_ms=result.timings.llm_ms,
                tool_ms=result.timings.tool_ms,
            ),
        )

    @app.post("/v1/reminders", status_code=201, response_model=ReminderResponse)
    async def create_reminder(
        body: ReminderRequest, request: Request
    ) -> ReminderResponse | JSONResponse:
        store: ReminderStore = request.app.state.reminders
        try:
            reminder = await asyncio.to_thread(
                store.add,
                body.text,
                body.due.timestamp(),
                now=clock(),
                room=body.room,
                satellite_id=body.satellite_id or (pucks.get(body.room) if body.room else None),
            )
        except ReminderError as error:
            return _error(422, "invalid_reminder", str(error))
        request.app.state.scheduler.wake()
        return ReminderResponse.of(reminder)

    @app.get("/v1/reminders", response_model=RemindersResponse)
    async def list_reminders(
        request: Request,
        state: Literal["pending", "delivered", "missed", "cancelled", "all"] = "pending",
    ) -> RemindersResponse:
        store: ReminderStore = request.app.state.reminders
        found = await asyncio.to_thread(store.listed, None if state == "all" else state)
        return RemindersResponse(reminders=[ReminderResponse.of(r) for r in found])

    @app.delete("/v1/reminders/{reminder_id}", response_model=ReminderResponse)
    async def cancel_reminder(
        request: Request,
        # What SQLite can hold as an id.
        reminder_id: Annotated[int, PathParam(ge=1, le=2**63 - 1)],
    ) -> ReminderResponse | JSONResponse:
        store: ReminderStore = request.app.state.reminders
        cancelled = await asyncio.to_thread(store.finish, reminder_id, "cancelled", now=clock())
        if cancelled is None:
            if await asyncio.to_thread(store.get, reminder_id) is None:
                return _error(404, "not_found", f"there is no reminder {reminder_id}")
            return _error(409, "not_pending", f"reminder {reminder_id} is no longer waiting")
        request.app.state.scheduler.wake()
        return ReminderResponse.of(cancelled)

    return app


def _home_assistant_in(configs: dict[str, ServerConfig]) -> tuple[str, str]:
    """Home Assistant's address and token file, from the tool server called
    `home-assistant` if there is one with a token in a file. So the one
    section deploy/setup.sh writes is enough for reminders to be spoken, and
    HA_URL is only for a Home Assistant that is not also a tool server."""
    config = configs.get("home-assistant")
    if config is None or not config.url or not config.token_file:
        return "", ""
    # Its tool server is at <address>/api/mcp..., so the address is what
    # comes before that, whatever path Home Assistant is served under.
    base, found, _ = config.url.strip().partition("/api/mcp")
    try:
        address = httpx.URL(base)
        usable = found and address.scheme in ("http", "https") and address.host
        usable = usable and not address.query and not address.fragment
    except Exception:  # whatever an odd address raises: it is just not used
        usable = False
    if not usable:
        log.warning("the home-assistant tool server's address is not one reminders can use")
        return "", ""
    return base.rstrip("/"), config.token_file


def _for_our_tool_servers(settings: Settings) -> dict[str, str]:
    """What a tool server started as a process is told: where to call the
    orchestrator back, and the time zone it keeps, so the two agree on what
    "six" means."""
    host = settings.orchestrator_host.strip()
    if host in ("0.0.0.0", "", "*"):
        host = "127.0.0.1"
    elif host == "::":
        host = "::1"
    if ":" in host:
        host = f"[{host}]"
    env = {"JARVIS_URL": f"http://{host}:{settings.orchestrator_port}"}
    if os.environ.get("TZ"):
        env["TZ"] = os.environ["TZ"]
    return env


async def _watch_for_leaving(request: Request, gone: asyncio.Event) -> None:
    """Sets `gone` when the caller closes the connection. The body has been
    read, so that is the next thing to arrive. If the connection cannot be
    watched, the caller is taken to be waiting."""
    try:
        while (await request.receive()).get("type") != "http.disconnect":
            pass
    except asyncio.CancelledError:
        raise
    except Exception as error:  # noqa: BLE001
        log.debug("could not watch for the caller leaving: %s", type(error).__name__)
        return
    gone.set()


async def _ended(task: "asyncio.Task[Any]") -> None:
    """Waits for a task that has been told to stop, and takes whatever it
    ended with, so that nothing is left running or unheard. Cancelled while
    it waits, it still waits, then raises the cancellation."""
    cancelled = False
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError:
            # Cancelled while waiting: it is still seen to its end, and the
            # cancellation is passed on afterwards.
            cancelled = True
    if not task.cancelled():
        task.exception()
    if cancelled:
        raise asyncio.CancelledError


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": code, "message": message})
