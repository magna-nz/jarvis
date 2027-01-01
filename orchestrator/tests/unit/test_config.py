import pytest
from pydantic import ValidationError

from jarvis_orchestrator.config import Settings


def settings(**env: str) -> Settings:
    """Settings from these values only, ignoring the machine's environment."""
    return Settings(_env_file=None, **env)


def test_defaults_work_with_everything_on_one_machine(monkeypatch):
    for name in ("LLM_BASE_URL", "LLM_MODEL", "ORCHESTRATOR_PORT", "LLM_REASONING_EFFORT"):
        monkeypatch.delenv(name, raising=False)
    s = settings()
    assert s.orchestrator_port == 8700
    assert s.llm_base_url == "http://localhost:11434/v1"
    assert s.llm_model == "qwen3:8b"
    assert s.llm_reasoning_effort == "none"
    assert s.session_idle_seconds == 300


def test_values_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "http://mac.local:11434/v1")
    monkeypatch.setenv("LLM_MODEL", "other:12b")
    monkeypatch.setenv("ORCHESTRATOR_PORT", "9000")
    monkeypatch.setenv("SESSION_IDLE_SECONDS", "45")
    s = Settings(_env_file=None)
    assert s.llm_base_url == "http://mac.local:11434/v1"
    assert s.llm_model == "other:12b"
    assert s.orchestrator_port == 9000
    assert s.session_idle_seconds == 45


def test_values_come_from_a_dotenv_file(tmp_path, monkeypatch):
    monkeypatch.delenv("LLM_MODEL", raising=False)
    env = tmp_path / ".env"
    env.write_text("LLM_MODEL=from-file:1b\nSOMETHING_ELSE=ignored\n")
    assert Settings(_env_file=env).llm_model == "from-file:1b"


def test_the_environment_wins_over_the_dotenv_file(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("LLM_MODEL=from-file:1b\n")
    monkeypatch.setenv("LLM_MODEL", "from-env:1b")
    assert Settings(_env_file=env).llm_model == "from-env:1b"


def test_a_trailing_slash_on_the_base_url_is_dropped():
    assert settings(llm_base_url="http://host:1/v1/ ").llm_base_url == "http://host:1/v1"


@pytest.mark.parametrize(
    "bad",
    [
        {"llm_base_url": "localhost:11434/v1"},
        {"llm_model": "  "},
        {"orchestrator_port": 0},
        {"orchestrator_port": 70000},
        {"session_idle_seconds": 0},
        {"session_max_exchanges": 0},
        {"llm_timeout_seconds": -1},
        {"llm_reasoning_effort": "loads"},
    ],
)
def test_bad_values_are_refused(bad):
    with pytest.raises(ValidationError):
        settings(**bad)


def test_reasoning_effort_may_be_empty_to_send_nothing():
    assert settings(llm_reasoning_effort="").llm_reasoning_effort == ""


def test_reminders_work_with_no_configuration():
    s = settings()
    assert s.reminders_file == "reminders.db"
    assert s.reminder_late_seconds == 3600
    assert s.ha_url == ""


def test_home_assistant_needs_its_token_file():
    with pytest.raises(ValidationError, match="HA_TOKEN_FILE"):
        settings(ha_url="http://localhost:8123")
    s = settings(ha_url=" http://localhost:8123/ ", ha_token_file="ha-token")
    assert s.ha_url == "http://localhost:8123"


@pytest.mark.parametrize("bad", ["localhost:8123", "http://", "http://ha:8123/?x=1"])
def test_a_home_assistant_address_that_cannot_be_used_is_refused(bad):
    with pytest.raises(ValidationError):
        settings(ha_url=bad, ha_token_file="ha-token")


def test_the_reminders_file_must_be_named():
    with pytest.raises(ValidationError):
        settings(reminders_file="  ")


def test_the_late_limit_cannot_be_so_short_that_every_reminder_is_missed():
    with pytest.raises(ValidationError):
        settings(reminder_late_seconds="0")
    assert settings(reminder_late_seconds="60").reminder_late_seconds == 60
