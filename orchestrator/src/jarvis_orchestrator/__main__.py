"""Runs the orchestrator: `uv run jarvis-orchestrator`."""

import logging

import uvicorn
from pydantic import ValidationError

from .app import create_app
from .config import Settings
from .tools import ToolConfigError


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        settings = Settings()
        app = create_app(settings)
    except (ValidationError, ToolConfigError) as error:
        raise SystemExit(f"jarvis-orchestrator: {error}") from None
    uvicorn.run(
        app,
        host=settings.orchestrator_host,
        port=settings.orchestrator_port,
        log_level="info",
    )


if __name__ == "__main__":
    main()
