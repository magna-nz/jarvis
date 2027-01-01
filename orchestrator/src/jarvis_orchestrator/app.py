"""The HTTP service: POST /v1/converse (SPEC.md, section 5.1)."""

import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.exceptions import HTTPException as StarletteHTTPException

from .config import Settings
from .llm import LLM, LLMError, LLMUnavailable, OpenAICompatibleLLM
from .sessions import SessionsFull, SessionStore
from .tools import Toolbox, Tools, load_server_configs
from .turn import Orchestrator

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


def create_app(
    settings: Settings | None = None,
    *,
    llm: LLM | None = None,
    tools: Tools | None = None,
    now: Callable[[], datetime] = datetime.now,
) -> FastAPI:
    """Builds the service. Tests pass their own LLM; otherwise one is made
    from the settings and closed when the service stops."""
    settings = settings or Settings()

    # Read here, not at startup, so a mistake in the file stops the service
    # with a clear message before it begins to listen.
    toolbox: Toolbox | None = None
    if tools is None:
        path = Path(settings.tools_config or "tools.toml")
        if settings.tools_config or path.is_file():
            toolbox = Toolbox.from_configs(
                load_server_configs(path),
                call_timeout_seconds=settings.tool_timeout_seconds,
                connect_timeout_seconds=settings.tool_connect_timeout_seconds,
                retry_seconds=settings.tool_retry_seconds,
                max_result_chars=settings.max_tool_result_chars,
            )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        owned = None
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
            app.state.orchestrator = Orchestrator(
                llm or owned,
                sessions,
                tools=tools or toolbox,
                max_tool_calls=settings.max_tool_calls_per_turn,
                turn_timeout_seconds=settings.turn_timeout_seconds,
                now=now,
            )
            # The host only: the address may carry a user name and password.
            log.info(
                "orchestrator ready: model=%s at %s",
                settings.llm_model,
                httpx.URL(settings.llm_base_url).host,
            )
            yield
        finally:
            if toolbox is not None:
                await toolbox.aclose()
            if owned is not None:
                await owned.aclose()

    app = FastAPI(title="Jarvis orchestrator", lifespan=lifespan)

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
        try:
            result = await orchestrator.converse(
                body.text, session_id=body.session_id, room=body.room
            )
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

    return app


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": code, "message": message})
