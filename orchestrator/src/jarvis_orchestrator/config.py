"""Settings, read from the environment and from an optional .env file.

Every value has a default that works with everything on one machine, so the
orchestrator starts with no configuration at all next to a local Ollama.
"""

from typing import Literal
from urllib.parse import urlsplit

import httpx
from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # "debug" also logs what the LLM server said when it refused a request,
    # which can include what the person said. Leave it at "info" in use.
    log_level: Literal["debug", "info", "warning", "error"] = "info"
    # Where the orchestrator listens.
    orchestrator_host: str = "127.0.0.1"
    orchestrator_port: int = Field(default=8700, ge=1, le=65535)

    # The LLM, through the OpenAI-compatible chat completions API. Moving the
    # model to another machine changes this one address.
    llm_base_url: str = "http://localhost:11434/v1"
    llm_model: str = "qwen3:8b"
    # Ollama ignores the key; a hosted or proxied endpoint may want one.
    llm_api_key: str = ""
    llm_timeout_seconds: float = Field(default=60.0, gt=0, allow_inf_nan=False)
    # How much a reasoning model thinks before it answers, sent as the API's
    # standard reasoning_effort. "none" turns thinking off, which a spoken
    # reply needs: measured on qwen3:8b, a one-sentence answer takes under a
    # second without it and over five with it. Empty sends nothing, for a
    # server that rejects the field.
    llm_reasoning_effort: str = "none"

    # A session is forgotten after this long with no request.
    session_idle_seconds: float = Field(default=300.0, gt=0, allow_inf_nan=False)
    # Past exchanges kept per session; older ones are dropped first.
    session_max_exchanges: int = Field(default=10, ge=1)
    # Sessions held at once; the longest idle is dropped to make room.
    session_max_count: int = Field(default=1000, ge=1)

    # The file that lists the tool servers. Empty means tools.toml in the
    # working directory if there is one, and no tools if there is not.
    tools_config: str = ""
    # The most tool calls one request may make before the LLM must answer.
    max_tool_calls_per_turn: int = Field(default=5, ge=1, le=50)
    # How long one request may take in all: every LLM call and tool call.
    turn_timeout_seconds: float = Field(default=120.0, gt=0, allow_inf_nan=False)
    # How long one tool call may take.
    tool_timeout_seconds: float = Field(default=10.0, gt=0, allow_inf_nan=False)
    # How long connecting to a tool server may take, and how long the
    # orchestrator waits for the servers when it starts.
    tool_connect_timeout_seconds: float = Field(default=10.0, gt=0, allow_inf_nan=False)
    # How long before a tool server that is down is tried again.
    tool_retry_seconds: float = Field(default=30.0, gt=0, allow_inf_nan=False)
    # The most text kept from one tool result, in characters.
    max_tool_result_chars: int = Field(default=4000, ge=100)
    # How often the names of the devices are read from Home Assistant, for
    # putting right a call that takes a device's name for a room. 0: never.
    devices_refresh_seconds: float = Field(default=300.0, ge=0, allow_inf_nan=False)

    # The longest utterance accepted, in characters.
    max_text_length: int = Field(default=2000, ge=1)

    # The file reminders are kept in, so they outlive a restart. It is made
    # when it is not there.
    reminders_file: str = "reminders.db"
    # A reminder found this long after its time, because the computer was off
    # or nothing could deliver it, is recorded as missed and not spoken.
    # At least a minute: a scheduler is never on the dot, and less would miss
    # every reminder.
    reminder_late_seconds: float = Field(default=3600.0, ge=60, allow_inf_nan=False)
    # How long before a reminder that could not be delivered is tried again.
    reminder_retry_seconds: float = Field(default=30.0, gt=0, allow_inf_nan=False)
    # Reminders that may be waiting at once.
    max_reminders: int = Field(default=200, ge=1)

    # Home Assistant, for speech the orchestrator starts itself: a reminder is
    # spoken on a puck, or shown as a notification. Empty means there is no
    # Home Assistant, and a reminder that fires is only written to the log.
    ha_url: str = ""
    # The file that holds a long-lived token for it and nothing else.
    # deploy/setup.sh makes one, at orchestrator/ha-token.
    ha_token_file: str = ""
    # An announcement is answered once it has been spoken, so this is long.
    ha_timeout_seconds: float = Field(default=30.0, gt=0, allow_inf_nan=False)

    @field_validator("reminders_file")
    @classmethod
    def _file_is_named(cls, value: str) -> str:
        if not value.strip() or "\x00" in value or value.strip().startswith(":"):
            raise ValueError("must be the path of a file")
        return value

    @field_validator("ha_url")
    @classmethod
    def _clean_ha_url(cls, value: str) -> str:
        return cls._clean_base_url(value) if value.strip() else ""

    @model_validator(mode="after")
    def _home_assistant_has_a_token(self) -> "Settings":
        if self.ha_url and not self.ha_token_file.strip():
            raise ValueError("HA_TOKEN_FILE must name the token's file when HA_URL is set")
        return self

    @field_validator("llm_base_url")
    @classmethod
    def _clean_base_url(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        if not value.startswith(("http://", "https://")):
            raise ValueError("must start with http:// or https://")
        if any(c.isspace() for c in value):
            raise ValueError("must not contain spaces")
        try:
            parts = urlsplit(value)
            _ = parts.port  # raises if the port is not a number from 0 to 65535
            host = httpx.URL(value).host
        except (ValueError, httpx.InvalidURL) as error:
            raise ValueError(f"is not a usable address: {error}") from error
        if not host:
            raise ValueError("must name a host")
        if "?" in value or "#" in value:
            # The path of each call is added to the end of this address.
            raise ValueError("must not have a query or a fragment")
        return value

    @field_validator("llm_api_key")
    @classmethod
    def _key_fits_a_header(cls, value: str) -> str:
        value = value.strip()
        if not value.isascii() or any(c.isspace() for c in value):
            raise ValueError("must be plain ASCII with no spaces")
        return value

    @field_validator("llm_reasoning_effort")
    @classmethod
    def _known_effort(cls, value: str) -> str:
        value = value.strip().lower()
        if value not in {"", "none", "minimal", "low", "medium", "high"}:
            raise ValueError("must be empty or one of none, minimal, low, medium, high")
        return value

    @field_validator("llm_model")
    @classmethod
    def _model_is_named(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be empty")
        return value
