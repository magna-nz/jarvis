"""`jarvis ask`: talk to the orchestrator from a terminal.

The same request a puck's words end up as, without Home Assistant, a
microphone or a speaker in the way. For trying things and for seeing where
the time goes.

    jarvis ask "what is the capital of France?"
    jarvis ask --room kitchen "turn on the lamp"
    jarvis ask                      # a conversation: one line at a time
"""

import argparse
import contextlib
import json
import math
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
        response = http.post("v1/converse", json=body)
    except httpx.TimeoutException:
        raise AskError("the orchestrator did not answer in time") from None
    except UnicodeError:
        raise AskError("what was asked is not valid text (UTF-8)") from None
    except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError) as error:
        raise AskError(
            f"cannot reach the orchestrator at {http.base_url} ({type(error).__name__}). "
            "Is it running? Start it with: uv run jarvis-orchestrator"
        ) from None
    try:
        answer = response.json()
    except (ValueError, RecursionError):
        answer = None
    if not isinstance(answer, dict):
        raise AskError(f"HTTP {response.status_code}, and not an answer from the orchestrator")
    if response.status_code != 200:
        message = answer.get("message") or answer.get("error") or "no reason given"
        raise AskError(f"{_printable(str(message))[:300]} (HTTP {response.status_code})")
    reply = answer.get("reply")
    if not isinstance(reply, str) or not reply.strip():
        raise AskError("the answer had no reply in it")
    return answer


def _printable(text: str) -> str:
    """Text that any terminal or pipe will take: a stray half of a character
    pair, which JSON can carry and UTF-8 cannot, becomes a question mark."""
    return text.encode("utf-8", "replace").decode("utf-8")


def _seconds(ms: Any) -> str:
    if isinstance(ms, bool) or not isinstance(ms, int | float):
        return "?"
    try:
        seconds = ms / 1000
    except OverflowError:
        return "?"
    return f"{seconds:.2f} s" if math.isfinite(seconds) and 0 <= seconds < 1e7 else "?"


def timing_line(answer: dict[str, Any]) -> str:
    timings = answer.get("timings")
    if not isinstance(timings, dict):
        return ""
    line = f"{_seconds(timings.get('total_ms'))} (LLM {_seconds(timings.get('llm_ms'))}"
    tool_ms = timings.get("tool_ms")
    if tool_ms and not isinstance(tool_ms, bool) and isinstance(tool_ms, int | float):
        line += f", tools {_seconds(tool_ms)}"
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
    if not math.isfinite(args.timeout) or not 0 < args.timeout <= 86400:
        print("jarvis: --timeout must be a number of seconds, more than 0", file=err)
        return 2
    address = _usable_address(args.url)
    if address is None:
        print(
            "jarvis: --url must be an http:// or https:// address, with no user name, "
            "query or fragment",
            file=err,
        )
        return 2
    text = " ".join(args.text).strip()
    if args.text and not text:
        # Given, but empty: most likely a shell variable with nothing in it.
        # Reading standard input instead would send something unintended.
        print("jarvis: nothing to ask: the text was empty", file=err)
        return 2
    try:
        return _run(args, text, address, stdin, out, err, client)
    except BrokenPipeError:
        # Whoever was reading has gone. There is nobody to tell.
        return 1
    except KeyboardInterrupt:
        print(file=err)
        return 130
    except Exception as error:  # noqa: BLE001 - a command should never show a traceback
        print(f"jarvis: something went wrong ({type(error).__name__})", file=err)
        return 1


def _usable_address(given: str) -> str | None:
    """The address with a trailing slash, so a path in it is kept; or None."""
    try:
        url = httpx.URL(given)
        usable = (
            url.scheme in ("http", "https")
            and bool(url.host)
            and not url.userinfo
            and not url.query
            and not url.fragment
        )
        if url.port is not None and not 0 < url.port < 65536:
            return None
    except Exception:  # noqa: BLE001 - whatever an odd address makes the parser raise
        return None
    if not usable or any(mark in given for mark in "?#@"):
        return None
    return given if given.endswith("/") else given + "/"


def _run(
    args: argparse.Namespace,
    text: str,
    address: str,
    stdin: Iterable[str] | None,
    out: TextIO,
    err: TextIO,
    client: Callable[..., httpx.Client],
) -> int:
    def one(http: httpx.Client, text: str, session_id: str | None) -> str | None:
        """Asks, prints, and returns the session the answer belongs to."""
        answer = ask(http, text, room=args.room, session_id=session_id)
        if args.json:
            print(_printable(json.dumps(answer, ensure_ascii=False)), file=out, flush=True)
        else:
            print(_printable(answer["reply"]), file=out, flush=True)
            if not args.quiet:
                timings = timing_line(answer)
                if timings:
                    print(f"  {timings}", file=err)
        found = answer.get("session_id")
        usable = isinstance(found, str) and found.strip() == found and 0 < len(found) <= 128
        return found if usable else None

    status = 0
    # No proxy and nothing else from the environment: this talks to a
    # service on the local network.
    with client(base_url=address, timeout=args.timeout, trust_env=False) as http:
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
        while True:
            if interactive:
                print("> ", end="", file=err, flush=True)
            try:
                line = next(source, None)
            except UnicodeDecodeError:
                print("jarvis: the input is not valid text (UTF-8)", file=err)
                return 1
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
                continue
            if session_id is None:
                # Without it the next line would start a new conversation
                # and look as if it belonged to this one.
                print("jarvis: the answer had no session id, so this cannot go on", file=err)
                return 1
    return status


def run() -> None:
    """The console command. Whatever happens, it ends with a status and
    without a traceback: even when its own output has been closed."""
    try:
        status = main()
    except Exception:  # noqa: BLE001 - e.g. standard error itself is closed
        status = 1
    try:
        sys.stdout.flush()
    except Exception:  # noqa: BLE001
        # The reader has gone. Point the stream somewhere harmless, so the
        # interpreter does not complain about it again on the way out.
        with contextlib.suppress(Exception):
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        status = status or 1
    sys.exit(status)
