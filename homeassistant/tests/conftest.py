"""Home Assistant's own test harness, with the integration from this repo."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from aiohttp import web
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.jarvis.const import CONF_URL, DOMAIN


@pytest.fixture(autouse=True)
def _custom_integrations(enable_custom_integrations: None) -> None:
    """Lets Home Assistant load custom_components/ in every test."""


@pytest.fixture(autouse=True)
async def _core(hass: HomeAssistant, _custom_integrations: None) -> None:
    """The conversation component leans on the core integration being up."""
    assert await async_setup_component(hass, "homeassistant", {})


class FakeOrchestrator:
    """A real HTTP server that answers as the orchestrator does.

    `status` and `answer` decide what the next request gets; `requests`
    keeps what was sent.
    """

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.status = 200
        self.answer: Any = None
        self.raw: bytes | None = None
        self.health: Any = {
            "status": "ok",
            "service": "jarvis-orchestrator",
            "model": "fake",
            "tool_servers": {},
        }
        self.health_status = 200
        self.delay = 0.0
        # Sent one after another with a pause between, in place of `raw`.
        self.pieces: list[bytes] | None = None
        self.headers: dict[str, str] = {}
        self.url = ""

    async def converse(self, request: web.Request) -> web.Response:
        body = await request.json()
        self.requests.append(body)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.pieces is not None:
            response = web.StreamResponse(status=self.status, headers=self.headers)
            await response.prepare(request)
            for piece in self.pieces:
                await response.write(piece)
                await asyncio.sleep(0.05)
            await response.write_eof()
            return response
        if self.raw is not None:
            return web.Response(status=self.status, body=self.raw, headers=self.headers)
        if self.answer is not None:
            return web.json_response(self.answer, status=self.status)
        return web.json_response(
            {
                "reply": f"Answer {len(self.requests)} to: {body['text']}",
                "session_id": body.get("session_id", "new"),
                "continue_listening": False,
                "timings": {"total_ms": 5, "llm_ms": 4, "tool_ms": 0},
            }
        )

    async def healthz(self, request: web.Request) -> web.Response:
        return web.json_response(self.health, status=self.health_status)


@asynccontextmanager
async def serving() -> AsyncIterator[FakeOrchestrator]:
    fake = FakeOrchestrator()
    app = web.Application()
    app.router.add_post("/v1/converse", fake.converse)
    app.router.add_get("/healthz", fake.healthz)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # noqa: SLF001
    fake.url = f"http://127.0.0.1:{port}"
    try:
        yield fake
    finally:
        await runner.cleanup()


@pytest.fixture
async def orchestrator(socket_enabled: None) -> AsyncIterator[FakeOrchestrator]:
    async with serving() as fake:
        yield fake


@pytest.fixture
async def jarvis(hass: HomeAssistant, orchestrator: FakeOrchestrator) -> MockConfigEntry:
    """The integration, set up and pointed at the fake orchestrator."""
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "conversation", {})
    entry = MockConfigEntry(domain=DOMAIN, title="Jarvis", data={CONF_URL: orchestrator.url})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry
