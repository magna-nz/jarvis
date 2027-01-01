import os

import pytest

_SETTINGS = [
    "ORCHESTRATOR_HOST", "ORCHESTRATOR_PORT", "LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY",
    "LLM_TIMEOUT_SECONDS", "LLM_REASONING_EFFORT", "SESSION_IDLE_SECONDS",
    "SESSION_MAX_EXCHANGES", "SESSION_MAX_COUNT", "MAX_TEXT_LENGTH", "TOOLS_CONFIG",
    "MAX_TOOL_CALLS_PER_TURN", "TOOL_TIMEOUT_SECONDS", "TOOL_CONNECT_TIMEOUT_SECONDS",
    "TOOL_RETRY_SECONDS", "MAX_TOOL_RESULT_CHARS", "TURN_TIMEOUT_SECONDS", "LOG_LEVEL",
    "JARVIS_URL", "REMINDERS_FILE", "REMINDER_LATE_SECONDS", "REMINDER_RETRY_SECONDS",
    "MAX_REMINDERS", "HA_URL", "HA_TOKEN_FILE", "HA_TIMEOUT_SECONDS",
    "DEVICES_REFRESH_SECONDS",
]  # fmt: skip


@pytest.fixture(autouse=True)
def _no_machine_settings(request, monkeypatch, tmp_path):
    """Tests must not depend on what this machine has exported. The live
    tests are the exception: they are meant to use the machine's LLM."""
    if request.node.get_closest_marker("live"):
        return
    # A tools.toml or .env beside the code belongs to the person, not the tests.
    monkeypatch.chdir(tmp_path)
    # Settings are read whatever their case, so remove them whatever their case.
    for name in list(os.environ):
        if name.upper() in _SETTINGS:
            monkeypatch.delenv(name)
