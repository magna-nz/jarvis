"""`jarvis ask`, with the orchestrator replaced by a canned HTTP answer."""

import io
import json

import httpx
import pytest

from jarvis_orchestrator import cli


class Run:
    """Runs the command against a handler; keeps what it sent and printed."""

    def __init__(self, handler=None) -> None:
        self.sent: list[dict] = []
        self.handler = handler or self.answer
        self.options: dict = {}
        self.out, self.err = io.StringIO(), io.StringIO()

    def answer(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        number = len(self.sent)
        return httpx.Response(
            200,
            json={
                "reply": f"Answer {number} to: {body['text']}",
                "session_id": body.get("session_id") or "s-new",
                "continue_listening": False,
                "timings": {"total_ms": 1234, "llm_ms": 1200, "tool_ms": 0},
            },
        )

    def _client(self, **options) -> httpx.Client:
        self.options = options

        def handle(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/v1/converse" and request.method == "POST"
            self.sent.append(json.loads(request.content))
            return self.handler(request)

        return httpx.Client(transport=httpx.MockTransport(handle), base_url=options["base_url"])

    def __call__(self, *argv: str, stdin: list[str] | None = None) -> int:
        return cli.main(
            list(argv), stdin=stdin, stdout=self.out, stderr=self.err, client=self._client
        )


def test_one_question_prints_the_reply_and_the_timings_apart():
    run = Run()
    assert run("ask", "what", "time", "is", "it") == 0
    assert run.sent == [{"text": "what time is it"}]
    assert run.out.getvalue() == "Answer 1 to: what time is it\n"
    assert run.err.getvalue().strip() == "1.23 s (LLM 1.20 s)"


def test_tool_time_is_shown_when_there_was_any():
    def with_tools(request):
        return httpx.Response(
            200,
            json={
                "reply": "Done.",
                "session_id": "s",
                "timings": {"total_ms": 2000, "llm_ms": 1500, "tool_ms": 450},
            },
        )

    run = Run(with_tools)
    assert run("ask", "lamp on") == 0
    assert run.err.getvalue().strip() == "2.00 s (LLM 1.50 s, tools 0.45 s)"


def test_room_and_session_are_passed_on():
    run = Run()
    assert run("ask", "--room", "kitchen", "--session", "abc", "lamp on") == 0
    assert run.sent == [{"text": "lamp on", "room": "kitchen", "session_id": "abc"}]


def test_quiet_prints_only_the_reply():
    run = Run()
    assert run("ask", "--quiet", "hi") == 0
    assert run.out.getvalue() == "Answer 1 to: hi\n" and run.err.getvalue() == ""


def test_json_prints_the_whole_answer_and_nothing_else():
    run = Run()
    assert run("ask", "--json", "hi") == 0
    answer = json.loads(run.out.getvalue())
    assert answer["reply"] == "Answer 1 to: hi" and answer["timings"]["total_ms"] == 1234
    assert run.err.getvalue() == ""


def test_an_answer_without_timings_is_still_printed():
    run = Run(lambda request: httpx.Response(200, json={"reply": "Hi.", "session_id": "s"}))
    assert run("ask", "hi") == 0
    assert run.out.getvalue() == "Hi.\n" and run.err.getvalue() == ""


def test_the_address_and_timeout_are_used_and_the_environment_is_not(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:1")
    run = Run()
    assert run("ask", "--url", "http://jarvis.test:9000", "--timeout", "3", "hi") == 0
    assert run.options == {
        "base_url": "http://jarvis.test:9000/",
        "timeout": 3.0,
        "trust_env": False,
    }


def test_the_address_can_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("JARVIS_URL", "http://elsewhere.test:8700")
    run = Run()
    assert run("ask", "hi") == 0
    assert run.options["base_url"] == "http://elsewhere.test:8700/"


def test_without_either_it_is_the_local_orchestrator(monkeypatch):
    monkeypatch.delenv("JARVIS_URL", raising=False)
    run = Run()
    assert run("ask", "hi") == 0
    assert run.options["base_url"] == "http://127.0.0.1:8700/"


def test_lines_on_standard_input_are_one_conversation():
    run = Run()
    assert run("ask", "--room", "office", stdin=["first\n", "\n", "  second  \n"]) == 0
    assert run.sent == [
        {"text": "first", "room": "office"},
        {"text": "second", "room": "office", "session_id": "s-new"},
    ]
    assert run.out.getvalue() == "Answer 1 to: first\nAnswer 2 to: second\n"


def test_a_conversation_goes_on_after_one_line_fails():
    def flaky(request):
        if json.loads(request.content)["text"] == "bad":
            return httpx.Response(502, json={"error": "llm_failed", "message": "nonsense"})
        return httpx.Response(200, json={"reply": "fine", "session_id": "s"})

    run = Run(flaky)
    assert run("ask", stdin=["bad\n", "good\n"]) == 1
    assert run.out.getvalue() == "fine\n"
    assert "nonsense (HTTP 502)" in run.err.getvalue()


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (httpx.Response(503, json={"error": "llm_unavailable", "message": "the LLM is down"}),
         "jarvis: the LLM is down (HTTP 503)"),
        (httpx.Response(422, json={"error": "invalid_request"}), "invalid_request (HTTP 422)"),
        (httpx.Response(500, text="<html>oops</html>"), "HTTP 500, and not an answer"),
        (httpx.Response(200, json=["not", "an", "object"]), "not an answer"),
        (httpx.Response(200, json={"session_id": "s"}), "no reply in it"),
    ],
)  # fmt: skip
def test_an_error_is_explained_and_the_exit_status_says_so(response, expected):
    run = Run(lambda request: response)
    assert run("ask", "hi") == 1
    assert run.out.getvalue() == ""
    assert expected in run.err.getvalue()


def test_an_orchestrator_that_is_not_running_is_said_plainly():
    def refused(request):
        raise httpx.ConnectError("connection refused")

    run = Run(refused)
    assert run("ask", "--url", "http://127.0.0.1:8700", "hi") == 1
    message = run.err.getvalue()
    assert "cannot reach the orchestrator at http://127.0.0.1:8700" in message
    assert "uv run jarvis-orchestrator" in message


def test_an_orchestrator_that_never_answers_is_said_plainly():
    def slow(request):
        raise httpx.ReadTimeout("too slow")

    run = Run(slow)
    assert run("ask", "hi") == 1
    assert "did not answer in time" in run.err.getvalue()


@pytest.mark.parametrize(
    "argv",
    [
        ["ask", "--url", "ftp://x", "hi"],
        ["ask", "--url", "not an address", "hi"],
        ["ask", "--url", "http://", "hi"],
        ["ask", "--timeout", "0", "hi"],
        ["ask", "--timeout", "-1", "hi"],
    ],
)
def test_wrong_use_is_refused_before_anything_is_sent(argv):
    run = Run()
    assert run(*argv) == 2
    assert run.sent == [] and run.err.getvalue().startswith("jarvis: ")


def test_no_command_or_an_unknown_option_is_a_usage_error(capsys):
    assert cli.main([]) == 2
    assert cli.main(["ask", "--nope"]) == 2
    assert "usage: jarvis" in capsys.readouterr().err


def test_help_exits_cleanly(capsys):
    assert cli.main(["ask", "--help"]) == 0
    assert "--room" in capsys.readouterr().out


# --- what the review found


def ok(**extra):
    return httpx.Response(200, json={"reply": "Hi.", "session_id": "s"} | extra)


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(307, headers={"Location": "http:a"}),
        httpx.Response(200, content=b"[" * 10000 + b"]" * 10000),
        httpx.Response(200, content=b'{"reply": "Hi.", "session_id": "s", "timings": '
                       b'{"total_ms": 1' + b"0" * 400 + b', "llm_ms": true, "tool_ms": "x"}}'),
        httpx.Response(200, content=b"\xff\xfe not text"),
        httpx.Response(200, json={"reply": "Hi.", "session_id": "s", "timings": [1, 2]}),
    ],
)  # fmt: skip
def test_no_answer_however_odd_makes_the_command_fall_over(response):
    run = Run(lambda request: response)
    assert run("ask", "hi") in (0, 1)
    assert "Traceback" not in run.err.getvalue()


def test_an_enormous_timing_is_shown_as_unknown_not_as_a_crash():
    run = Run(lambda request: ok(timings={"total_ms": 10**400, "llm_ms": True, "tool_ms": 0}))
    assert run("ask", "hi") == 0
    assert run.out.getvalue() == "Hi.\n"
    assert run.err.getvalue().strip() == "? (LLM ?)"


def test_a_reply_that_is_not_proper_text_is_still_printed():
    run = Run(lambda request: httpx.Response(
        200, content=b'{"reply": "half \\ud800 pair", "session_id": "s"}'))  # fmt: skip
    out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
    status = cli.main(["ask", "hi"], stdout=out, stderr=run.err, client=run._client)
    out.flush()
    assert status == 0
    assert out.buffer.getvalue().decode() == "half ? pair\n"


def test_input_that_is_not_text_is_refused_plainly():
    def lines():
        yield "fine\n"
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    run = Run()
    assert cli.main(["ask"], stdin=lines(), stdout=run.out, stderr=run.err, client=run._client) == 1
    assert run.out.getvalue() == "Answer 1 to: fine\n"
    assert "not valid text" in run.err.getvalue()


def test_a_reader_that_went_away_ends_it_quietly():
    class Closed(io.StringIO):
        def write(self, text):
            raise BrokenPipeError

    run = Run()
    status = cli.main(["ask", "hi"], stdout=Closed(), stderr=run.err, client=run._client)
    assert status == 1 and "Traceback" not in run.err.getvalue()


def test_a_conversation_cannot_go_on_without_a_session():
    run = Run(lambda request: httpx.Response(200, json={"reply": "ok"}))
    assert run("ask", stdin=["one\n", "two\n"]) == 1
    assert len(run.sent) == 1  # it stopped rather than start a second conversation
    assert "session" in run.err.getvalue()


def test_an_empty_session_in_the_answer_does_not_replace_the_one_in_use():
    run = Run(lambda request: httpx.Response(200, json={"reply": "ok", "session_id": ""}))
    assert run("ask", "--session", "mine", stdin=["one\n", "two\n"]) == 1
    assert run.sent[0]["session_id"] == "mine" and len(run.sent) == 1


def test_a_reply_of_nothing_but_spaces_is_not_an_answer():
    run = Run(lambda request: httpx.Response(200, json={"reply": "  \n", "session_id": "s"}))
    assert run("ask", "hi") == 1
    assert "no reply" in run.err.getvalue()


@pytest.mark.parametrize("text", [[""], ["  "], ["", " "]])
def test_text_that_is_given_but_empty_is_not_a_request_for_a_conversation(text):
    run = Run()
    assert run("ask", *text, stdin=["do not send this\n"]) == 2
    assert run.sent == []
    assert "nothing to ask" in run.err.getvalue()


@pytest.mark.parametrize(
    "argv",
    [
        ["ask", "--timeout", "nan", "hi"],
        ["ask", "--timeout", "inf", "hi"],
        ["ask", "--url", "http://xn--", "hi"],
        ["ask", "--url", "http://host?api=test", "hi"],
        ["ask", "--url", "http://host/#part", "hi"],
        ["ask", "--url", "http://user:secret@host", "hi"],
    ],
)
def test_more_wrong_use_is_refused_before_anything_is_sent(argv):
    run = Run()
    assert run(*argv) == 2
    assert run.sent == [] and run.err.getvalue().startswith("jarvis: ")
    assert "secret" not in run.err.getvalue()


def test_an_address_with_a_path_keeps_it():
    run = Run()
    run.handler = lambda request: ok()
    seen = []

    def client(**options):
        def handle(request):
            seen.append(str(request.url))
            return ok()

        return httpx.Client(transport=httpx.MockTransport(handle), base_url=options["base_url"])

    assert cli.main(["ask", "--url", "http://host/jarvis/", "hi"], stdout=run.out,
                    stderr=run.err, client=client) == 0  # fmt: skip
    assert seen == ["http://host/jarvis/v1/converse"]


# --- second review round


@pytest.mark.parametrize("session", ["  ", " s", "s" * 129, 7, None])
def test_a_session_id_that_could_not_be_sent_back_ends_the_conversation(session):
    run = Run(lambda request: httpx.Response(200, json={"reply": "ok", "session_id": session}))
    assert run("ask", stdin=["one\n", "two\n"]) == 1
    assert len(run.sent) == 1


@pytest.mark.parametrize("port", ["-1", "0", "99999"])
def test_an_impossible_port_is_refused(port):
    run = Run()
    assert run("ask", "--url", f"http://host:{port}", "hi") == 2
    assert run.sent == []


def test_the_real_command_ends_quietly_when_nobody_is_reading(tmp_path):
    """A real pipe whose reader has gone, and standard error closed as well."""
    import subprocess
    import sys

    script = (
        "import sys, httpx\n"
        "from jarvis_orchestrator import cli\n"
        "answer = lambda request: httpx.Response(200, json={'reply': 'x' * 100000, "
        "'session_id': 's'})\n"
        "real = cli.main\n"
        "cli.main = lambda: real(['ask', 'hi'], client=lambda **o: httpx.Client("
        "transport=httpx.MockTransport(answer), base_url=o['base_url']))\n"
        "cli.run()\n"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", script], stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    process.stdout.close()  # the reader goes away before anything is written
    with process.stderr:
        errors = process.stderr.read().decode()
    assert process.wait(timeout=20) == 1
    assert "Traceback" not in errors and "Exception ignored" not in errors


# --- what the verifier found


@pytest.mark.parametrize(
    "argv",
    [["ask", "--timeout", "1e300", "hi"], ["ask", "--url", "http://@127.0.0.1:8700", "hi"]],
)
def test_two_more_options_that_cannot_be_right(argv):
    run = Run()
    assert run(*argv) == 2 and run.sent == []


def test_text_that_cannot_be_sent_as_text_is_not_blamed_on_the_orchestrator():
    run = Run()
    assert run("ask", "caf\udce9") == 1  # how a stray byte in the arguments arrives
    assert "not valid text" in run.err.getvalue()
    assert "cannot reach" not in run.err.getvalue()


def test_a_path_in_the_address_is_kept_without_a_slash_on_the_end():
    seen = []

    def client(**options):
        def handle(request):
            seen.append(str(request.url))
            return ok()

        return httpx.Client(transport=httpx.MockTransport(handle), base_url=options["base_url"])

    run = Run()
    assert cli.main(["ask", "--url", "http://host/jarvis", "hi"], stdout=run.out,
                    stderr=run.err, client=client) == 0  # fmt: skip
    assert seen == ["http://host/jarvis/v1/converse"]
