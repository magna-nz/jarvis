"""The whole service over real HTTP, with a stand-in LLM server.

Nothing is faked inside the orchestrator: it runs under uvicorn on a real
port, builds its own LLM client from settings, and that client talks over a
real socket to a second server that speaks the OpenAI chat API.
"""

import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from jarvis_orchestrator.app import create_app
from jarvis_orchestrator.config import Settings
from tests.fakes import FakeLLMServer, free_port, serve


@pytest.fixture
def llm_server() -> Iterator[tuple[FakeLLMServer, str]]:
    fake = FakeLLMServer()
    with serve(fake.app) as url:
        yield fake, url


def orchestrator(llm_url: str, **settings) -> Iterator[httpx.Client]:
    options = {"llm_base_url": f"{llm_url}/v1", "llm_model": "fake-model"} | settings
    with (
        serve(create_app(Settings(_env_file=None, **options))) as url,
        httpx.Client(base_url=url, timeout=10) as http,
    ):
        yield http


@pytest.fixture
def jarvis(llm_server) -> Iterator[httpx.Client]:
    yield from orchestrator(llm_server[1])


def test_a_question_is_answered_through_the_llm(jarvis, llm_server):
    fake, _ = llm_server
    response = jarvis.post(
        "/v1/converse",
        json={"text": "What is the capital of France?", "room": "kitchen", "language": "en"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["reply"] == "Answer 1 to: What is the capital of France?"
    assert body["continue_listening"] is False
    assert body["session_id"]

    (request,) = fake.requests
    assert request["model"] == "fake-model"
    assert request["stream"] is False
    assert request["reasoning_effort"] == "none"
    assert [m["role"] for m in request["messages"]] == ["system", "user"]
    assert "from the kitchen" in request["messages"][0]["content"]


def test_a_follow_up_carries_the_conversation(jarvis, llm_server):
    fake, _ = llm_server
    first = jarvis.post("/v1/converse", json={"text": "first question"}).json()
    second = jarvis.post(
        "/v1/converse", json={"text": "second question", "session_id": first["session_id"]}
    ).json()
    assert second["session_id"] == first["session_id"]
    assert second["reply"] == "Answer 2 to: second question"
    assert [(m["role"], m["content"]) for m in fake.requests[1]["messages"][1:]] == [
        ("user", "first question"),
        ("assistant", "Answer 1 to: first question"),
        ("user", "second question"),
    ]


def test_separate_sessions_stay_separate(jarvis, llm_server):
    fake, _ = llm_server
    jarvis.post("/v1/converse", json={"text": "kitchen question", "session_id": "kitchen-1"})
    jarvis.post("/v1/converse", json={"text": "bedroom question", "session_id": "bedroom-1"})
    assert [m["content"] for m in fake.requests[1]["messages"][1:]] == ["bedroom question"]


def test_a_session_is_forgotten_after_the_idle_period(llm_server):
    fake, url = llm_server
    for jarvis in orchestrator(url, session_idle_seconds=1.0):
        jarvis.post("/v1/converse", json={"text": "remember this", "session_id": "s"})
        jarvis.post("/v1/converse", json={"text": "still there?", "session_id": "s"})
        assert len(fake.requests[1]["messages"]) == 4  # system, user, assistant, user
        time.sleep(1.2)
        response = jarvis.post("/v1/converse", json={"text": "and now?", "session_id": "s"})
        assert response.json()["session_id"] == "s"
        assert [m["role"] for m in fake.requests[2]["messages"]] == ["system", "user"]


def test_no_api_key_sends_no_authorization_and_a_key_is_sent(llm_server):
    fake, url = llm_server
    for jarvis in orchestrator(url):
        jarvis.post("/v1/converse", json={"text": "hi"})
    for jarvis in orchestrator(url, llm_api_key="sk-test"):
        jarvis.post("/v1/converse", json={"text": "hi"})
    assert fake.auth_headers == [None, "Bearer sk-test"]


def test_an_llm_error_is_a_502_and_the_next_request_works(jarvis, llm_server):
    fake, _ = llm_server
    fake.behaviour = "error"
    failed = jarvis.post("/v1/converse", json={"text": "hi", "session_id": "s"})
    assert failed.status_code == 502
    assert failed.json()["error"] == "llm_failed"
    assert "HTTP 500" in failed.json()["message"]

    fake.behaviour = "ok"
    worked = jarvis.post("/v1/converse", json={"text": "hi again", "session_id": "s"})
    assert worked.status_code == 200
    # The failed turn left nothing behind in the conversation.
    assert [m["content"] for m in fake.requests[-1]["messages"][1:]] == ["hi again"]


@pytest.mark.parametrize("behaviour", ["garbage", "empty"])
def test_a_useless_llm_answer_is_a_502(jarvis, llm_server, behaviour):
    llm_server[0].behaviour = behaviour
    response = jarvis.post("/v1/converse", json={"text": "hi"})
    assert response.status_code == 502
    assert response.json()["error"] == "llm_failed"


def test_a_slow_llm_is_a_503_within_the_timeout(llm_server):
    fake, url = llm_server
    fake.behaviour, fake.delay = "slow", 3.0
    for jarvis in orchestrator(url, llm_timeout_seconds=0.3):
        started = time.monotonic()
        response = jarvis.post("/v1/converse", json={"text": "hi"})
        assert response.status_code == 503
        assert response.json()["error"] == "llm_unavailable"
        assert time.monotonic() - started < 2.0


def test_an_llm_that_is_not_there_is_a_503():
    for jarvis in orchestrator(f"http://127.0.0.1:{free_port()}"):
        response = jarvis.post("/v1/converse", json={"text": "hi"})
        assert response.status_code == 503
        assert response.json()["error"] == "llm_unavailable"
        # The service itself is still up.
        assert jarvis.get("/healthz").status_code == 200


def test_a_bad_request_never_reaches_the_llm(jarvis, llm_server):
    assert jarvis.post("/v1/converse", json={"text": "  "}).status_code == 422
    missing = jarvis.post("/v1/converse", json={})
    assert missing.status_code == 422
    assert missing.json() == {"error": "invalid_request", "message": "text: Field required"}
    assert jarvis.post("/v1/converse", content=b"{nope").status_code == 422
    assert llm_server[0].requests == []


def test_many_rooms_at_once_each_get_their_own_answer(jarvis, llm_server):
    fake, _ = llm_server
    fake.behaviour, fake.delay = "slow", 0.2

    def ask(n: int) -> dict:
        return jarvis.post(
            "/v1/converse", json={"text": f"question {n}", "session_id": f"room-{n}"}
        ).json()

    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=8) as pool:
        answers = list(pool.map(ask, range(8)))
    assert [a["reply"] for a in answers] == [f"Answer 1 to: question {n}" for n in range(8)]
    assert [a["session_id"] for a in answers] == [f"room-{n}" for n in range(8)]
    # Eight answers of 0.2s each took far less than 1.6s: they ran together.
    assert time.monotonic() - started < 1.2


def test_two_requests_in_one_session_at_once_both_land_in_order(jarvis, llm_server):
    fake, _ = llm_server
    fake.behaviour, fake.delay = "slow", 0.2
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(jarvis.post, "/v1/converse", json={"text": t, "session_id": "s"})
            for t in ("one", "two")
        ]
        assert all(f.result().status_code == 200 for f in futures)
    # Whichever went second saw the first already in the conversation.
    assert sorted(len(r["messages"]) for r in fake.requests) == [2, 4]
