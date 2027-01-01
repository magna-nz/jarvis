"""Runs the orchestrator: `uv run jarvis-orchestrator`."""

import logging

import uvicorn
from pydantic import ValidationError

from .app import create_app
from .config import Settings
from .reminders import ReminderStoreError
from .tools import ToolConfigError


def main() -> None:
    try:
        settings = Settings()
        logging.basicConfig(
            level=settings.log_level.upper(),
            format="%(asctime)s %(levelname)s %(name)s %(message)s",
        )
        if settings.log_level != "debug":
            # The HTTP libraries log every request with its address and the
            # server's status line. That is noise in daily use, and neither
            # is ours to vouch for.
            for noisy in ("httpx", "httpx2", "httpcore", "httpcore2"):
                logging.getLogger(noisy).setLevel(logging.WARNING)
        app = create_app(settings)
    except (ValidationError, ToolConfigError, ReminderStoreError) as error:
        raise SystemExit(f"jarvis-orchestrator: {error}") from None
    uvicorn.run(
        app,
        host=settings.orchestrator_host,
        port=settings.orchestrator_port,
        log_level="info",
    )


if __name__ == "__main__":
    main()
