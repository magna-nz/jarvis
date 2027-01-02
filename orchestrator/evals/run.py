"""Runs the requests in requests.toml against one or more models.

    uv run python -m evals.run --model qwen3:8b --model another:tag --runs 3

For each model it starts a real orchestrator on a free port, with a tool
server shaped like Home Assistant's (tests/fake_home_server.py) and the
reminders tool, and asks every request `--runs` times. Each answer is judged
by what happened (evals/judge.py). Results go to evals/results/<model>.json,
and evals/RESULTS.md is rewritten from every file there.

Only the OpenAI-compatible API is used: the model is whatever LLM_BASE_URL
serves under that name. Run from the orchestrator directory.
"""

import argparse
import json
import math
import re
import statistics
import sys
import tempfile
import threading
import time
import tomllib
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import uvicorn

from jarvis_orchestrator.app import create_app
from jarvis_orchestrator.config import Settings

from .judge import After, judge

HERE = Path(__file__).parent
HOME_SERVER = HERE.parent / "tests" / "fake_home_server.py"
KINDS = ("home", "state", "reminder", "answer")


def load_cases(path: Path = HERE / "requests.toml") -> tuple[dict[str, dict[str, str]], list[dict]]:
    """The house and the requests. Every request has an id, a kind and words."""
    loaded = tomllib.loads(path.read_text())
    house, cases = loaded["house"], loaded["case"]
    ids = [case["id"] for case in cases]
    if len(set(ids)) != len(ids):
        raise ValueError("two requests have the same id")
    for case in cases:
        if case["kind"] not in KINDS or not case["say"].strip():
            raise ValueError(f"{case['id']}: not a kind of request that is known")
        named = [*case.get("expect_on", []), *case.get("expect_off", []),
                 *case.get("given_state", {})]  # fmt: skip
        if unknown := [name for name in named if name not in house]:
            raise ValueError(f"{case['id']}: no device called {unknown}")
    return house, cases


class Stack:
    """An orchestrator for one model, with a house and reminders of its own."""

    def __init__(
        self, model: str, house: dict[str, dict[str, str]], reasoning: str | None = None
    ) -> None:
        self.model, self.house = model, house
        self._dir = tempfile.TemporaryDirectory(prefix="jarvis-eval-")
        work = Path(self._dir.name)
        self.state = work / "house.json"
        self.set_house("on", {})
        config = work / "tools.toml"
        config.write_text(
            "[servers.home-assistant]\n"
            f"command = {json.dumps(sys.executable)}\n"
            f"args = [{json.dumps(str(HOME_SERVER))}]\n"
            f"cwd = {json.dumps(str(HOME_SERVER.parent.parent))}\n"
            f"env = {{ HOME_STATE_FILE = {json.dumps(str(self.state))} }}\n\n"
            '[servers.reminders]\ncommand = "jarvis-tool-reminders"\n'
        )
        from tests.fakes import free_port

        port = free_port()
        settings = Settings().model_copy(
            update={
                "llm_model": model,
                "tools_config": str(config),
                "reminders_file": str(work / "reminders.db"),
                "ha_url": "",
                "orchestrator_host": "127.0.0.1",
                "orchestrator_port": port,
                "devices_refresh_seconds": 2.0,
                "log_level": "warning",
                **({"llm_reasoning_effort": reasoning} if reasoning else {}),
            }
        )
        self.reasoning = settings.llm_reasoning_effort
        self._server = uvicorn.Server(
            uvicorn.Config(create_app(settings), host="127.0.0.1", port=port, log_level="warning")
        )
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        # Longer than a turn may take, so the service always answers first
        # and nothing of one request is still running during the next.
        self.http = httpx.Client(
            base_url=f"http://127.0.0.1:{port}",
            timeout=settings.turn_timeout_seconds + 60,
            # Straight to our own server, whatever proxy the environment names.
            trust_env=False,
        )

    def __enter__(self) -> "Stack":
        try:
            self._start()
        except BaseException:
            self.__exit__()
            raise
        return self

    def _start(self) -> None:
        self._thread.start()
        deadline = time.monotonic() + 60
        wanted = {"home-assistant": "connected", "reminders": "connected"}
        while True:
            # Our own server, listening: an answer on the port is not enough,
            # for another program may have taken it first.
            if not self._thread.is_alive():
                raise RuntimeError("the orchestrator stopped while starting")
            if self._server.started:
                try:
                    if self.http.get("/healthz").json()["tool_servers"] == wanted:
                        break
                except httpx.HTTPError:
                    pass
            if time.monotonic() > deadline:
                raise RuntimeError("the orchestrator did not come up with both tool servers")
            time.sleep(0.2)
        # The devices' names are read in the background just after the start.
        time.sleep(3)

    def __exit__(self, *_: object) -> None:
        self.http.close()
        self._server.should_exit = True
        if self._thread.is_alive():
            self._thread.join(timeout=30)
        if self._thread.is_alive():
            # Still using its files: leave them for the system to clear.
            print("the orchestrator did not stop; its files are left in place", file=sys.stderr)
            return
        self._dir.cleanup()

    def set_house(self, start: str, given: dict[str, str]) -> None:
        house = {name: {**about, "state": start} for name, about in self.house.items()}
        for name, state in given.items():
            house[name]["state"] = state
        self.state.write_text(json.dumps(house))

    def reminders(self, state: str = "all") -> list[dict[str, Any]]:
        response = self.http.get("/v1/reminders", params={"state": state})
        return response.raise_for_status().json()["reminders"]

    def ask(self, case: dict[str, Any]) -> tuple[After, dict[str, int]]:
        """Sets the scene, asks once, and looks at what happened."""
        self.set_house(case.get("start", "on"), case.get("given_state", {}))
        for reminder in self.reminders("pending"):
            self.http.delete(f"/v1/reminders/{reminder['id']}").raise_for_status()
        if left := self.reminders("pending"):
            raise RuntimeError(f"reminders from the last request are still waiting: {left}")
        if case.get("expect_reminder", {}).keys() & {"day", "hour", "next"}:
            _clear_of_midnight()
        now = datetime.now().astimezone()
        for given in case.get("given_reminders", []):
            due = now.timestamp() + given["in_minutes"] * 60
            body = {
                "text": given["text"],
                "due": datetime.fromtimestamp(due).astimezone().isoformat(),
            }
            self.http.post("/v1/reminders", json=body).raise_for_status()
        given_ids = frozenset(r["id"] for r in self.reminders("pending"))
        # Everything there was before, so that only what this request made
        # is new, whatever has become of it by the time we look.
        old_ids = frozenset(r["id"] for r in self.reminders("all")) - given_ids
        calls_file = Path(f"{self.state}.calls")
        calls_file.unlink(missing_ok=True)
        asked_at = datetime.now().astimezone()
        started = time.monotonic()
        body = {"text": case["say"]}
        if case.get("room"):
            body["room"] = case["room"]
        reply, error, timings = "", "", {}
        try:
            response = self.http.post("/v1/converse", json=body)
            if response.status_code == 200:
                reply, timings = response.json()["reply"], response.json()["timings"]
            else:
                error = f"HTTP {response.status_code}"
        except httpx.HTTPError as problem:
            error = type(problem).__name__
        if not timings:
            # A request that failed still took its time.
            timings = {"total_ms": int((time.monotonic() - started) * 1000)}
        house = {name: about["state"] for name, about in json.loads(self.state.read_text()).items()}
        calls = []
        if calls_file.exists():
            calls = [json.loads(line) for line in calls_file.read_text().splitlines()]
        reminders = [r for r in self.reminders("all") if r["id"] not in old_ids]
        return After(reply, house, reminders, asked_at, error, given_ids, calls), timings


def _clear_of_midnight(margin_seconds: float = 300) -> None:
    """Waits out the last minutes of the day: "tomorrow" asked just before
    midnight and acted on just after it is a different day."""
    now = datetime.now()
    midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    if (midnight - now).total_seconds() < margin_seconds:
        time.sleep((midnight - now).total_seconds() + 1)


def run_model(
    model: str, runs: int, only: str | None, reasoning: str | None = None
) -> dict[str, Any]:
    house, cases = load_cases()
    if only:
        cases = [case for case in cases if re.search(only, case["id"])]
    results = []
    with Stack(model, house, reasoning) as stack:
        thinking = stack.reasoning
        # Not timed: the first request loads the model.
        stack.http.post("/v1/converse", json={"text": "Hello."})
        for number, case in enumerate(cases, 1):
            for run in range(runs):
                after, timings = stack.ask(case)
                verdict = judge(case, after, list(house))
                results.append(
                    {
                        "id": case["id"],
                        "kind": case["kind"],
                        "run": run,
                        "passed": verdict.passed,
                        "why": verdict.why,
                        "reply": after.reply,
                        "error": after.error,
                        # What the home tools were asked for, and the new reminders.
                        "calls": after.calls,
                        "reminders": [
                            {
                                "text": r["text"],
                                "due": r["due"],
                                "room": r["room"],
                                "state": r["state"],
                            }
                            for r in after.reminders
                            if r["id"] not in after.given_ids
                        ],
                        "timings": timings,
                    }
                )
                mark = "ok  " if verdict.passed else "FAIL"
                print(f"[{model}] {number}/{len(cases)} {mark} {case['id']} {verdict.why or ''}",
                      flush=True)  # fmt: skip
    return {
        "model": model,
        # How much the model was let think before answering (LLM_REASONING_EFFORT).
        "reasoning": thinking,
        "when": datetime.now().astimezone().isoformat(timespec="seconds"),
        "runs": runs,
        "requests": len(cases),
        "results": results,
    }


def summary(result: dict[str, Any]) -> dict[str, Any]:
    """Accuracy over every run, by kind and in all, and how long answers took."""
    rows = result["results"]
    out: dict[str, Any] = {
        "model": result["model"],
        "reasoning": result.get("reasoning", "none"),
        "runs": result["runs"],
    }
    for kind in (*KINDS, "all"):
        of_kind = [row for row in rows if kind in ("all", row["kind"])]
        out[kind] = (sum(row["passed"] for row in of_kind), len(of_kind))
    times = sorted(row["timings"]["total_ms"] for row in rows if row["timings"])
    out["median_ms"] = round(statistics.median(times)) if times else None
    # Nine in ten took this long or less.
    out["p90_ms"] = times[math.ceil(len(times) * 0.9) - 1] if times else None
    # A request is reliable when every run of it passed.
    by_id: dict[str, list[bool]] = {}
    for row in rows:
        by_id.setdefault(row["id"], []).append(row["passed"])
    out["always_right"] = (sum(all(v) for v in by_id.values()), len(by_id))
    out["never_right"] = sorted(i for i, v in by_id.items() if not any(v))
    return out


def report(results_dir: Path = HERE / "results") -> str:
    """RESULTS.md, from every result file there is."""
    found = [summary(json.loads(path.read_text())) for path in sorted(results_dir.glob("*.json"))]
    found.sort(key=lambda s: -s["all"][0] / max(s["all"][1], 1))

    def share(pair: tuple[int, int]) -> str:
        return f"{100 * pair[0] / pair[1]:.0f}% ({pair[0]}/{pair[1]})" if pair[1] else "-"

    lines = [
        "# Model evaluation results",
        "",
        "Written by `uv run python -m evals.run`. Every request in `requests.toml` is",
        "asked several times; a run passes when what happened is what should have.",
        "Times are for the whole request on the machine that ran it.",
        "",
        "Only `qwen3:8b` with thinking off has been run since the reminders tool began",
        "taking a length of time as said. Every other row is from the tool before that,",
        "so its reminders column is not comparable.",
        "",
        "| Model | Thinking | All runs | Always right | Devices | State | Reminders | Answers "
        "| Median | 90% under |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for s in found:
        lines.append(
            f"| `{s['model']}` | {s['reasoning']} | {share(s['all'])} "
            f"| {s['always_right'][0]}/{s['always_right'][1]} "
            f"| {share(s['home'])} | {share(s['state'])} | {share(s['reminder'])} "
            f"| {share(s['answer'])} | {s['median_ms']} ms | {s['p90_ms']} ms |"
        )
    lines.append("")
    for s in found:
        if s["never_right"]:
            lines += [
                f"`{s['model']}` (thinking {s['reasoning']}) never got right: "
                + ", ".join(s["never_right"])
                + ".",
                "",
            ]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--model", action="append", default=[], help="a model to run; repeatable")
    parser.add_argument("--runs", type=int, default=3, help="times each request is asked")
    parser.add_argument("--only", help="run only requests whose id matches this")
    parser.add_argument(
        "--reasoning",
        help="how much the model may think first: none, low, medium or high "
        "(default: LLM_REASONING_EFFORT)",
    )
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs must be at least 1")
    results = HERE / "results"
    results.mkdir(exist_ok=True)
    for model in args.model:
        result = run_model(model, args.runs, args.only, args.reasoning)
        if not args.only:
            name = re.sub(r"[^a-z0-9.]+", "-", f"{model}-{result['reasoning']}".lower()).strip("-")
            (results / f"{name}.json").write_text(json.dumps(result, indent=1) + "\n")
        print(json.dumps(summary(result)))
    if not args.only:
        (HERE / "RESULTS.md").write_text(report(results))
        print(f"wrote {HERE / 'RESULTS.md'}")


if __name__ == "__main__":
    main()
