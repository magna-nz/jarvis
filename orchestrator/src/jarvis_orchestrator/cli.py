"""`jarvis ask`: talk to the orchestrator from a terminal.

The same request a puck's words end up as, without Home Assistant, a
microphone or a speaker in the way. For trying things and for seeing where
the time goes.

    jarvis ask "what is the capital of France?"
    jarvis ask --room kitchen "turn on the lamp"
    jarvis ask                      # a conversation: one line at a time
"""

import argparse
import json
import os
import sys
from collections.abc import Callable, Iterable
from typing import Any, TextIO

import httpx

DEFAULT_URL = "http://127.0.0.1:8700"


class AskError(Exception):
    """The question could not be answered. The message is for the person."""


def ask(
    http: httpx.Client, text: str, *, room: str | None, session_id: str | None
) -> dict[str, Any]:
    """Sends one utterance. Returns the orchestrator's answer as it came."""
    body: dict[str, Any] = {"text": text}
    if room:
        body["room"] = room
    if session_id:
        body["session_id"] = session_id
    try:
        response = http.post("/v1/converse", json=body)
    except httpx.TimeoutException:
        raise AskError("the orchestrator did not answer in time") from None
    except httpx.HTTPError as error:
        raise AskError(
            f"cannot reach the orchestrator at {http.base_url} ({type(error).__name__}). "
            "Is it running? Start it with: uv run jarvis-orchestrator"
        ) from None
    try:
        answer = response.json()
    except ValueError:
        answer = None
    if not isinstance(answer, dict):
        raise AskError(f"HTTP {response.status_code}, and not an answer from the orchestrator")
    if response.status_code != 200:
        message = answer.get("message") or answer.get("error") or "no reason given"
        raise AskError(f"{message} (HTTP {response.status_code})")
    if not isinstance(answer.get("reply"), str):
        raise AskError("the answer had no reply in it")
    return answer


def _seconds(ms: Any) -> str:
    return f"{ms / 1000:.2f} s" if isinstance(ms, int | float) else "?"


def timing_line(answer: dict[str, Any]) -> str:
    timings = answer.get("timings")
    if not isinstance(timings, dict):
        return ""
    line = f"{_seconds(timings.get('total_ms'))} (LLM {_seconds(timings.get('llm_ms'))}"
    if timings.get("tool_ms"):
        line += f", tools {_seconds(timings.get('tool_ms'))}"
    return line + ")"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="jarvis", description="Talk to the Jarvis orchestrator.")
    commands = parser.add_subparsers(dest="command", required=True)
    ask_command = commands.add_parser(
        "ask",
        help="ask one thing, or start a conversation",
        description="Ask one thing, or leave the text out to have a conversation.",
    )
    ask_command.add_argument("text", nargs="*", help="what to say; leave out for a conversation")
    ask_command.add_argument("--room", help="the room the request comes from, e.g. kitchen")
    ask_command.add_argument("--session", help="carry on an earlier conversation by its id")
    ask_command.add_argument(
        "--url",
        default=os.environ.get("JARVIS_URL", DEFAULT_URL),
        help=f"where the orchestrator is (default: $JARVIS_URL or {DEFAULT_URL})",
    )
    ask_command.add_argument(
        "--timeout", type=float, default=130.0, help="seconds to wait for an answer"
    )
    ask_command.add_argument(
        "--json", action="store_true", help="print the whole answer as JSON, and nothing else"
    )
    ask_command.add_argument(
        "--quiet", action="store_true", help="print the reply only, without the timings"
    )
    return parser


def main(
    argv: list[str] | None = None,
    *,
    stdin: Iterable[str] | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    client: Callable[..., httpx.Client] = httpx.Client,
) -> int:
    """Returns the exit status: 0 answered, 1 not answered, 2 used wrongly."""
    out = stdout or sys.stdout
    err = stderr or sys.stderr
    try:
        args = _parser().parse_args(argv)
    except SystemExit as stop:
        return int(stop.code or 0)
    if args.timeout <= 0:
        print("jarvis: --timeout must be more than 0", file=err)
        return 2
    try:
        url = httpx.URL(args.url)
        usable = url.scheme in ("http", "https") and bool(url.host)
    except httpx.InvalidURL:
        usable = False
    if not usable:
        print("jarvis: --url must be an http:// or https:// address", file=err)
        return 2

    def one(http: httpx.Client, text: str, session_id: str | None) -> str | None:
        """Asks, prints, and returns the session to carry on with."""
        answer = ask(http, text, room=args.room, session_id=session_id)
        if args.json:
            print(json.dumps(answer, ensure_ascii=False), file=out, flush=True)
        else:
            print(answer["reply"], file=out, flush=True)
            if not args.quiet:
                timings = timing_line(answer)
                if timings:
                    print(f"  {timings}", file=err)
        found = answer.get("session_id")
        return found if isinstance(found, str) else session_id

    text = " ".join(args.text).strip()
    status = 0
    # No proxy and nothing else from the environment: this talks to a
    # service on the local network.
    with client(base_url=args.url, timeout=args.timeout, trust_env=False) as http:
        if text:
            try:
                one(http, text, args.session)
            except AskError as error:
                print(f"jarvis: {error}", file=err)
                status = 1
            return status

        # A conversation: each line is said in the same session as the last.
        lines = stdin if stdin is not None else sys.stdin
        interactive = stdin is None and sys.stdin.isatty()
        session_id = args.session
        if interactive:
            print("Type a line and press Return. Ctrl-D or an empty line ends it.", file=err)
        source = iter(lines)
        try:
            while True:
                if interactive:
                    print("> ", end="", file=err, flush=True)
                line = next(source, None)
                if line is None:
                    break
                if not line.strip():
                    if interactive:
                        break
                    continue  # a blank line in a file is not the end of it
                try:
                    session_id = one(http, line.strip(), session_id)
                except AskError as error:
                    print(f"jarvis: {error}", file=err)
                    status = 1
        except KeyboardInterrupt:
            print(file=err)
            return 130
    return status


def run() -> None:
    sys.exit(main())
