"""Runs the orchestrator: `uv run jarvis-orchestrator`."""

import logging

import uvicorn
from pydantic import ValidationError

from .app import create_app
from .config import Settings
from .tools import ToolConfigError


def main() -> None:
    try:
        settings = Settings()
        logging.basicConfig(
            level=settings.log_level.upper(),
            format="%(asctime)s %(levelname)s %(name)s %(message)s",
        )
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
