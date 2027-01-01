"""The endpoint's contract, with the service in-process and a scripted LLM."""

from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from jarvis_orchestrator.app import create_app
from jarvis_orchestrator.config import Settings
from jarvis_orchestrator.llm import LLMError, LLMUnavailable
from tests.fakes import FakeLLM


def client(llm: FakeLLM, **settings) -> TestClient:
    app = create_app(
        Settings(_env_file=None, **settings), llm=llm, now=lambda: datetime(2027, 1, 4, 7, 5)
    )
    return TestClient(app)


def test_healthz_says_the_service_is_up_without_calling_the_llm():
    llm = FakeLLM()
    with client(llm, llm_model="some-model") as http:
        response = http.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "service": "jarvis-orchestrator",
        "model": "some-model",
        "tool_servers": {},
    }
    assert llm.calls == []


def test_converse_matches_the_spec():
    body = {
        "text": "what's the weather doing tomorrow",
        "session_id": "01JCX4",
        "satellite_id": "assist_satellite.kitchen",
        "room": "kitchen",
        "language": "en",
    }
    with client(FakeLLM("Showers in the morning, clearing by lunch.")) as http:
        response = http.post("/v1/converse", json=body)
    assert response.status_code == 200
    answer = response.json()
    timings = answer.pop("timings")
    assert answer == {
        "reply": "Showers in the morning, clearing by lunch.",
        "session_id": "01JCX4",
        "continue_listening": False,
    }
    assert set(timings) == {"total_ms", "llm_ms", "tool_ms"}
    assert all(type(value) is int and value >= 0 for value in timings.values())
    assert timings["llm_ms"] <= timings["total_ms"] and timings["tool_ms"] == 0


def test_only_text_is_required_and_a_session_id_is_made():
    with client(FakeLLM("Hello.")) as http:
        response = http.post("/v1/converse", json={"text": "hello"})
    assert response.status_code == 200
    assert response.json()["reply"] == "Hello."
    assert len(response.json()["session_id"]) >= 16


def test_the_returned_session_id_continues_the_conversation():
    llm = FakeLLM("Paris.", "About two million.")
    with client(llm) as http:
        first = http.post("/v1/converse", json={"text": "capital of France?"}).json()
        http.post(
            "/v1/converse", json={"text": "how many people?", "session_id": first["session_id"]}
        )
    assert [m["content"] for m in llm.calls[1][1:]] == [
        "capital of France?", "Paris.", "how many people?",
    ]  # fmt: skip


def test_the_room_reaches_the_prompt_and_is_not_taken_from_the_text():
    llm = FakeLLM("ok")
    with client(llm) as http:
        http.post("/v1/converse", json={"text": "I am in the garage", "room": "kitchen"})
    system = llm.calls[0][0]["content"]
    assert "from the kitchen" in system
    assert "garage" not in system


def test_surrounding_space_is_trimmed_from_the_text():
    llm = FakeLLM("ok")
    with client(llm) as http:
        http.post("/v1/converse", json={"text": "  hello there \n"})
    assert llm.calls[0][-1]["content"] == "hello there"


def test_unknown_fields_are_ignored():
    with client(FakeLLM("ok")) as http:
        response = http.post("/v1/converse", json={"text": "hi", "future_field": {"a": 1}})
    assert response.status_code == 200


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"text": ""},
        {"text": "   "},
        {"text": None},
        {"text": 42},
        {"text": "hi", "session_id": "x" * 129},
        {"text": "hi", "room": "x" * 101},
        {"session_id": "abc"},
    ],
)
def test_a_bad_request_is_refused_without_calling_the_llm(body):
    llm = FakeLLM()
    with client(llm) as http:
        response = http.post("/v1/converse", json=body)
    assert response.status_code == 422
    assert llm.calls == []


def test_a_body_that_is_not_json_is_refused():
    with client(FakeLLM()) as http:
        response = http.post(
            "/v1/converse", content="not json", headers={"content-type": "application/json"}
        )
    assert response.status_code == 422


def test_text_over_the_limit_is_refused_without_calling_the_llm():
    llm = FakeLLM()
    with client(llm, max_text_length=10) as http:
        ok = http.post("/v1/converse", json={"text": "x" * 10})
        too_long = http.post("/v1/converse", json={"text": "x" * 11})
    assert ok.status_code == 200
    assert too_long.status_code == 422
    assert too_long.json()["error"] == "text_too_long"
    assert len(llm.calls) == 1


def test_an_unreachable_llm_is_a_503():
    with client(FakeLLM(LLMUnavailable("the LLM could not be reached (ConnectError)"))) as http:
        response = http.post("/v1/converse", json={"text": "hi"})
    assert response.status_code == 503
    assert response.json() == {
        "error": "llm_unavailable",
        "message": "the LLM could not be reached (ConnectError)",
    }


def test_a_failing_llm_is_a_502():
    with client(FakeLLM(LLMError("the LLM answered HTTP 500: boom"))) as http:
        response = http.post("/v1/converse", json={"text": "hi"})
    assert response.status_code == 502
    assert response.json()["error"] == "llm_failed"


def test_the_service_recovers_after_the_llm_fails():
    with client(FakeLLM(LLMUnavailable("down"), "Back again.")) as http:
        assert http.post("/v1/converse", json={"text": "hi"}).status_code == 503
        assert http.post("/v1/converse", json={"text": "hi"}).json()["reply"] == "Back again."


def test_only_post_is_allowed_on_converse():
    with client(FakeLLM()) as http:
        assert http.get("/v1/converse").status_code == 405
