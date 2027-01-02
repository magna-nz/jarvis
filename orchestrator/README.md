# Orchestrator

The brain: it takes what was said, asks the LLM, and returns what to say.
[SPEC.md](../SPEC.md) sections 4.2 and 5.1 are the design.

It answers questions and calls tools on the tool servers listed in
`tools.toml`, Home Assistant's own among them. Home Assistant's Jarvis agent
sends it requests.

## Run it

Needs [uv](https://docs.astral.sh/uv/) and an LLM behind the OpenAI-compatible
API. With the platform from [deploy/](../deploy/README.md) running, Ollama is
already there and no configuration is needed.

```bash
cd orchestrator
uv run jarvis-orchestrator
```

Then, from another terminal:

```bash
uv run jarvis ask "What is the capital of France?"
```

```text
Paris.
  0.84 s (LLM 0.84 s)
```

That is the same request Home Assistant will send, without Home Assistant in
the way. See [Ask from a terminal](#ask-from-a-terminal). Or with `curl`:

```bash
curl -s localhost:8700/v1/converse -H 'content-type: application/json' -d '{"text": "What is the capital of France?", "room": "kitchen"}'
```

```json
{"reply": "The capital of France is Paris.", "session_id": "5b1c…", "continue_listening": false, "timings": {"total_ms": 840, "llm_ms": 840, "tool_ms": 0}}
```

Send the `session_id` back with the next request to continue the same
conversation. A conversation is forgotten after five minutes with no request.

## Ask from a terminal

```bash
uv run jarvis ask "what time is it?"
```

```bash
uv run jarvis ask --room kitchen "turn on the lamp"
```

```bash
uv run jarvis ask
```

The last one, with no text, is a conversation: type a line, read the answer,
type the next. Every line is in the same session, so a follow-up is
understood. An empty line or Ctrl-D ends it. Lines piped in work the same
way, except that a blank line is skipped rather than ending it.

| Option | |
|---|---|
| `--room` | The room the request comes from. |
| `--session` | Carry on an earlier conversation by its id. |
| `--url` | Where the orchestrator is. Default: `$JARVIS_URL`, or `http://127.0.0.1:8700`. |
| `--timeout` | Seconds to wait. Default 130. |
| `--json` | Print the whole answer as JSON and nothing else. |
| `--quiet` | Print the reply only. |

The reply goes to standard output and the timings to standard error, so the
reply can be piped on its own. The exit status is 0 for an answer, 1 when
there was none (the reason is printed), and 2 for a wrong option. Text that
is given but empty, as from an unset shell variable, is a wrong option and
not a request for a conversation.

## The endpoint

`POST /v1/converse`

| Field | | |
|---|---|---|
| `text` | required | What was said. |
| `session_id` | optional | Continues a conversation. One is made if absent. |
| `room` | optional | Where the request came from. Given to the LLM as context. |
| `satellite_id` | optional | The puck. Accepted; a reminder made over `/v1/reminders` is what uses one. |
| `language` | optional | Accepted; the LLM replies in the language it is spoken to. |

| Status | Meaning |
|---|---|
| 200 | `reply`, `session_id`, `continue_listening`, `timings`. Still 200 when a tool failed: the reply says so |
| 422 | The request was not valid; the LLM was not called. |
| 502 | The LLM answered, but with an error or nothing usable. |
| 503 | The LLM could not be reached, or did not answer in time. |

A 503 is also the answer when every conversation allowed is in the middle of
a turn (`"error": "busy"`).

**A caller that stops waiting cancels its turn.** If the connection closes
before the answer is ready (the caller timed out, or went away), the LLM
call in progress is dropped, no more are made, and nothing is added to the
conversation: an answer nobody heard is not part of it. What a tool had
already done stays done, and a tool call in flight is abandoned. A warning
says so, with no words from the request in it:

```text
WARNING jarvis_orchestrator.turn the caller gave up after 30012 ms, "waiting for the LLM (call 2)": the turn was cancelled and nothing was saved to conversation "803b…"; tools that had already run: ["demo__set_lamp"]
```

If the caller leaves in the instant the answer is ready, it is already
saved; a warning says that too.

Every error, 422 included, carries
`{"error": "<code>", "message": "<what happened>"}`. A failed turn
is not added to the conversation, so the same question can simply be asked
again. One caution: if a tool had already acted before the turn failed, asking
again acts again.

`timings` says where the time went, in milliseconds: `total_ms`, `llm_ms` and
`tool_ms`. The log has more.

`GET /healthz` says the service is up, as `{"status": "ok", "service":
"jarvis-orchestrator", ...}` with the model and the tool servers. It does not
call the LLM. The Home Assistant agent looks for that `service` before it
accepts an address.

## Reminders

The orchestrator keeps reminders in a SQLite file, so one made before a
restart still fires after it, and delivers each when it falls due.

"Remind me at six to ring Mum" reaches them through the `reminders` tool
server, `jarvis-tool-reminders`, which is part of this package and gives the
LLM three tools: set one, list them, cancel one. `deploy/setup.sh` adds it to
`tools.toml`; by hand it is:

```toml
[servers.reminders]
command = "jarvis-tool-reminders"
```

The orchestrator runs it from where it is installed beside itself, and tells
it where to call back (`JARVIS_URL`) and the time zone it keeps (`TZ`).

Cancelling is strict. "Cancel the reminder about the bins" cancels the one
reminder that has every word asked for; if none or more than one does,
nothing is cancelled and Jarvis says what is waiting. Only "all" or "every"
cancels them all.

**How a time is understood.** The LLM is not trusted with date arithmetic.
It passes the time and the day as they were said, and the tool server works
out the moment and says it back ("Reminder set for 6 PM: ring Mum"), so a
wrong one is heard.

| Said | Means |
|---|---|
| "at six", no am or pm | The next six o'clock: 6 PM if said at 2 PM, 6 AM tomorrow if said at 8 PM |
| "at six in the morning", "6pm", "18:30", "noon" | Exactly that, the next time it comes |
| "tomorrow at six", another day with no am or pm | The one in waking hours: one to six is the afternoon, seven to eleven the morning |
| "tonight at nine" | This evening |
| "on Friday at ten" | The next Friday; today's name means today |
| "in twenty minutes", "in two hours", "in an hour and a half" | That long from now. The words are passed as said and the tool counts the minutes; a time of day sent with them is not used |
| "tomorrow", a day with no time | 9 AM that day |
| no time at all | No reminder: Jarvis asks when |

Two things a small model does are allowed for. It names today's weekday when
no day was said, so today's name is read as no day. Asked for a reminder
with no time, it passes the time it is now, so a time within a minute of now
is refused as no time at all. Both were measured with `qwen3:8b`.

The reminder's room is the request's. Its puck is the one last heard from in
that room, which the orchestrator remembers from the requests it is sent.

They can also be made by hand:

```bash
curl -s localhost:8700/v1/reminders -H 'content-type: application/json' \
  -d '{"text": "ring Mum", "due": "2027-01-04T18:00:00+13:00"}'
curl -s localhost:8700/v1/reminders            # those waiting; ?state=missed, ?state=all
curl -s -X DELETE localhost:8700/v1/reminders/1
```

`due` is a moment with its offset from UTC. `room` and `satellite_id` are
optional.

**Where it is delivered.** Through Home Assistant, when the orchestrator
knows where it is: either from `HA_URL` and `HA_TOKEN_FILE`, or, when those
are empty, from the `home-assistant` server in `tools.toml` if it has a
`token_file`, which is what `deploy/setup.sh` writes. Then a reminder
with a `satellite_id` is spoken on that puck through Home Assistant's
`assist_satellite.announce`. With no puck, a puck that is switched off, or if
speaking fails, it appears as a notification in Home Assistant. With no
`HA_URL`, it is written to the log as a warning and nothing else, so it is
lost with `LOG_LEVEL=error`. The token `deploy/setup.sh` makes at `ha-token` works for
this.

**Late and missed.** A reminder found up to an hour late, because the
computer was off or Home Assistant was down, is still delivered and says when
it was due. Later than that it is recorded as missed and not spoken. A failed
delivery is retried every thirty seconds until then.

**The log.** Each reminder that fires or is missed writes one line,
`reminder {"id": 3, "state": "delivered", "how": "announced", "room":
"Kitchen", "late_s": 0.4}`. The words are not in it: they may have been
spoken in a room. `?state=missed` lists what was missed, with its words.

| Variable | Default | |
|---|---|---|
| `REMINDERS_FILE` | `reminders.db` | Made when it is not there. A database that is not reminders is refused |
| `REMINDER_LATE_SECONDS` | `3600` | Later than this, a reminder is missed, not spoken. At least 60 |
| `REMINDER_RETRY_SECONDS` | `30` | Before a failed delivery is tried again |
| `MAX_REMINDERS` | `200` | Reminders that may be waiting at once |
| `HA_URL` | empty | Home Assistant's address, e.g. `http://localhost:8123`. Empty: taken from `tools.toml` |
| `HA_TOKEN_FILE` | empty | The file holding a long-lived token; needed with `HA_URL` |
| `HA_TIMEOUT_SECONDS` | `30` | An announcement answers once it has been spoken |

Anyone who can reach the orchestrator's port can make a reminder, as they can
already ask it a question. It listens on this machine only unless
`ORCHESTRATOR_HOST` says otherwise.

## Timings and the log

Every request that is taken on writes one line, whatever became of it: the
word `turn`, then JSON. A request refused as not valid (422) never starts a
turn and writes none, and `LOG_LEVEL=warning` or `error` switches the line
off.

```text
2027-01-02 21:14:03,512 INFO jarvis_orchestrator.turns turn {"outcome": "ok", "session": "803b…", "room": "kitchen", "total_ms": 1870, "wait_ms": 0, "llm_ms": 1862, "llm_calls": 2, "tool_ms": 7, "tools": [{"name": "demo__set_lamp", "ms": 7, "ok": true}], "text_chars": 16, "reply_chars": 15, "exchanges": 1}
```

| Field | |
|---|---|
| `outcome` | `ok`, `llm_unavailable`, `llm_failed`, `busy`, `cancelled` or `error` |
| `cancelled_by`, `stage` | Only when cancelled: `caller` (it stopped waiting) or `service` (it was stopping), and what the turn was doing |
| `total_ms` | The whole request |
| `wait_ms` | Waiting for an earlier request in the same conversation to finish |
| `llm_ms`, `llm_calls` | Time in the LLM, and how many times it was asked |
| `tools` | Each tool call in order: its name, how long it took, and whether it worked |
| `tool_ms` | All the tool calls together |
| `text_chars`, `reply_chars` | How long the request and the reply were |
| `exchanges` | How many exchanges the conversation now holds |

What was said and what was answered are never in the log, only their lengths.
A failed request is logged too, with the time it had spent. When the LLM
server refuses a request, what it said is left out as well, because it can
quote the request back. The same goes for the detail of a connection that
broke, to the LLM or to a tool server: the log names the kind of failure
only. `LOG_LEVEL=debug` shows the rest, and is for debugging only.
The HTTP libraries' own line for every request to the LLM and to tool servers
is switched off too, unless `LOG_LEVEL=debug`.

To see only these lines:

```bash
uv run jarvis-orchestrator 2>&1 | grep --line-buffered ' turn {'
```

The line has its own logger, `jarvis_orchestrator.turns`.

## Configuration

Environment variables, or a `.env` file in this directory (copy
`.env.example`). Every value has a default.

| Variable | Default | |
|---|---|---|
| `ORCHESTRATOR_HOST` | `127.0.0.1` | `0.0.0.0` to be reachable from a container or another machine |
| `ORCHESTRATOR_PORT` | `8700` | |
| `LLM_BASE_URL` | `http://localhost:11434/v1` | Any OpenAI-compatible endpoint |
| `LLM_MODEL` | `qwen3:8b` | Provisional; issue #7 picks the real one |
| `LLM_API_KEY` | empty | Sent as a bearer token if set |
| `LOG_LEVEL` | `info` | `debug`, `info`, `warning` or `error` |
| `LLM_TIMEOUT_SECONDS` | `60` | |
| `LLM_REASONING_EFFORT` | `none` | See below |
| `SESSION_IDLE_SECONDS` | `300` | |
| `SESSION_MAX_EXCHANGES` | `10` | Past exchanges sent to the LLM |
| `SESSION_MAX_COUNT` | `1000` | Conversations held at once; the longest idle is dropped to make room |
| `MAX_TEXT_LENGTH` | `2000` | Longest `text` accepted, in characters |

`LLM_TIMEOUT_SECONDS` is a limit on one whole answer from the LLM, not on each
read. A request that uses tools asks the LLM more than once; the limit on the
whole request is `TURN_TIMEOUT_SECONDS`.

The platform's `deploy/.env` and this configuration are separate. Moving the
model to another machine means changing `OLLAMA_HOST_IP` there for Home
Assistant **and** `LLM_BASE_URL` here.

**Reasoning is off by default.** `qwen3` thinks before it answers unless told
not to. Measured here, a one-sentence answer takes about 0.8 seconds with
`LLM_REASONING_EFFORT=none` and over 5 seconds without it. The setting is the
API's standard `reasoning_effort` field, not something specific to Ollama. Set
it to empty to send nothing, for a server that rejects the field.

## Tools

The orchestrator is an MCP client. Each tool server it should use is listed in
`tools.toml` in this directory (copy `tools.toml.example`), or in the file
`TOOLS_CONFIG` names. With no file there are no tools.

```toml
[servers.home-assistant]          # reached over HTTP
url = "http://localhost:8123/api/mcp/assist"
token_file = "/path/to/orchestrator/ha-token"   # a file holding the token
only = ["intent__HassTurnOn", "intent__HassTurnOff"]   # offer just these

[servers.reminders]               # started as a local process
command = "jarvis-tool-reminders"
```

Everything here is on your own machines: HTTP is only how two local programs
talk.

### Home Assistant's tools

Home Assistant has its own MCP server, and that is how Jarvis switches
devices. [`deploy/setup.sh`](../deploy/README.md#the-orchestrator) connects
it: it adds the server in Home Assistant, makes a token for the orchestrator
in `orchestrator/ha-token` (readable only by you, ignored by git), and, if
there is no `tools.toml` yet, writes one with the section above. Restart the
orchestrator afterwards; `GET /healthz` then shows `home-assistant` as
`connected`.

```bash
uv run jarvis ask "turn off the kitchen lights"
uv run jarvis ask --room Bedroom "turn off the light"
```

- **Which devices.** The address ends in `/api/mcp/assist`, which offers only
  the devices exposed to Assist in Home Assistant, and nothing that
  administers it.
- **Which tools.** `only` lists the tools offered to the LLM, by Home
  Assistant's names. Home Assistant has about thirty; offering them all adds
  roughly 3,000 tokens to every request, which took a request from about one
  second to about eight on the Mac, and a small model picks worse from a long
  list. The file starts with four: on, off, set a light, and read the state.
- **The room.** Home Assistant's tools take a device's `name`, an `area` and
  a `domain`, not a `room`, so the orchestrator cannot fill the room in for
  them. The prompt tells the LLM to: "the light" from the bedroom is sent as
  area Bedroom, domain light. For that to work the room a request comes from
  must be the name of an area in Home Assistant, and the device must be in
  that area.
- **Two mistakes put right.** A small model makes two mistakes with these
  tools that no wording of the prompt cured without causing worse ones, so
  the orchestrator corrects them itself, for any tool that takes `name`,
  `area` and `domain` and no `room`. Asked for "the lamp", the model passes
  the name "Lamp": the name is taken out, and the call becomes the lights in
  the area it gave, or else in the room the request came from. (With no area
  and no room nothing is changed: a domain alone would be every light in the
  house.) And given a device by name, the model adds the room it is in: if
  the server answers with an error, the call is made once more without the
  area. (Not after a timeout: the first call may still be running.) One
  `domain` passed as text where the tool takes a list is made a list: the
  server would turn the call away for its shape alone.
  An area is never tried alone, so a device that does not exist switches
  nothing.
- **A device whose name sounds like a room.** Asked for "the ceiling
  lights", the model asks for the lights in an area called Ceiling, and
  Home Assistant finds no such area. So every five minutes
  (`DEVICES_REFRESH_SECONDS`) the orchestrator asks Home Assistant's
  `GetLiveContext` tool what the devices are called, and puts that call
  right itself: when no area has that name and exactly one device of that
  kind has a name starting with it, the call names that device. A real
  area always wins, and two devices that both fit change nothing. The list
  is read in the background, never while someone is waiting, and a read
  that fails keeps the last list. `GetLiveContext` must be among the tools
  the server may offer (`only`), as it is in the file `deploy/setup.sh`
  writes.
- **A device named from a room with lights of its own.** "Put the ceiling
  lights on", said in the bedroom, is sometimes sent as the lights in the
  Bedroom. The turn's tools are told what was said, and when a call names
  no device and is for the room the request came from, and the words hold
  the whole name of exactly one device and nothing else but the words of
  asking for it ("turn", "the", "on", "please"), the call names that device
  and no area. Any other word ("except", "kitchen", "then", another
  device) leaves the call as the model sent it.
  Measured on the evaluation's request: `gemma4:12b` 0 in 10 before and 10
  in 10 after; `qwen3:8b` 20 in 20 both ways on the day, having missed it
  in earlier runs.
- The list is not put in the prompt. That was tried and measured: the
  model found the ceiling lights five times in ten, and took "the lamp" for
  the device called Reading Lamp ten times in ten.
- Typed into Home Assistant's Assist box, "turn off the kitchen lights" is
  handled by Home Assistant itself and never reaches the orchestrator. That
  is the local-first setting, and it is the faster path.

Secrets:

- A token is read at each connection from the file `token_file` names, which
  holds the token and nothing else, or from the environment variable
  `token_env` names. That variable must be exported where the orchestrator
  runs; it is **not** read from `orchestrator/.env`. The token never goes in
  `tools.toml`.
- A `url` may not carry a user name, password or query string. Keep tokens
  out of the path too: requests to a tool server are logged with their
  address.
- A token file is protected only by its permissions: any program running as
  you can read it, a tool server started with `command` included.
- A server started with `command` does not inherit the orchestrator's
  environment, which holds the LLM key and other servers' tokens. It gets
  `PATH`, `HOME` and a few like them, plus whatever its own `env` lists.

How it behaves:

- **At start** it connects to every server and reads its tool list. Each tool
  is offered to the LLM as `<server>__<tool>`, in letters, digits and single
  underscores: `home-assistant`'s `intent__HassTurnOff` is offered as
  `home_assistant__intent_HassTurnOff`. Anything else in a name can lose the
  call: with qwen3:8b on Ollama a hyphen in the name lost every call, and a
  second pair of underscores five in six, with no error. A server's `only`
  list limits which of its tools are offered; a name there that the server
  does not have is warned about once.
- **The room.** If a tool takes a `room` argument, the LLM is not shown it.
  The orchestrator fills it in from the request, and anything the LLM puts
  there is thrown away.
- **A server that is down** costs its own tools and nothing else. It is tried
  again every `TOOL_RETRY_SECONDS`; `GET /healthz` shows which are connected.
  A server that dies mid-run is reconnected the same way. A connected server
  is asked for its tool list again on the same interval, which notices one
  that died while idle and picks up tools it has added or removed.
- **A tool that cannot be offered** is skipped with a warning in the log: one
  whose full name is over 64 characters, or whose argument schema is over
  8000 characters or is not valid JSON.
- **A tool that fails**, is unknown, is given bad arguments or takes longer
  than `TOOL_TIMEOUT_SECONDS` produces an error message that goes back to the
  LLM, which tells the person what went wrong. The request still succeeds.
- **A limit** of `MAX_TOOL_CALLS_PER_TURN` calls per request. After that the
  LLM is asked once more for an answer with the tools withdrawn. The whole
  request, every LLM call and tool call together, has `TURN_TIMEOUT_SECONDS`;
  past that it is a 503.
- **Only what was offered** at the start of a request can be called in it.
- **Trust.** What a tool returns goes to the LLM, and the prompt tells the LLM
  not to take instructions from it. That is a request to the model, not a
  guarantee: only connect tool servers you trust.
- **Memory.** Only what was said and what was answered is kept in the
  conversation, not the tool calls in between.
- **A mistake in the file** stops the orchestrator at start with the reason.

| Variable | Default | |
|---|---|---|
| `TOOLS_CONFIG` | empty | The tool server file. Empty means `tools.toml` here if it exists |
| `MAX_TOOL_CALLS_PER_TURN` | `5` | |
| `TURN_TIMEOUT_SECONDS` | `120` | For one whole request |
| `TOOL_TIMEOUT_SECONDS` | `10` | For one tool call |
| `TOOL_CONNECT_TIMEOUT_SECONDS` | `10` | For connecting, and for waiting at start |
| `TOOL_RETRY_SECONDS` | `30` | Before a server that is down is tried again |
| `MAX_TOOL_RESULT_CHARS` | `4000` | The most text kept from one tool result |
| `DEVICES_REFRESH_SECONDS` | `300` | How often the devices' names are read from Home Assistant, to put right a call that takes a device's name for a room; `0` never |

To try it without Home Assistant, point it at the small tool server the tests
use:

```toml
[servers.demo]
command = "uv"
args = ["run", "python", "tests/fake_tool_server.py"]
```

Then ask it to "turn on the lamp" with a `room`, or "what is today's password".

## Choosing the model

[evals/](evals/README.md) holds sixty real requests and a runner that puts
them to any model through a real orchestrator, judging each answer by what
happened to the house and the reminders. [evals/RESULTS.md](evals/RESULTS.md)
is the table it writes.

```bash
uv run python -m evals.run --model qwen3:8b --runs 3
```

Run it before changing `LLM_MODEL`, and after a change to the prompt that is
meant to help every model.

## Tests

```bash
uv run pytest                  # unit and integration tests; nothing else needed
uv run pytest tests/unit       # unit tests only, a few seconds
uv run pytest -m live          # against the real LLM; needs Ollama running
uv run ruff check . && uv run ruff format --check .
```

| Group | What it checks | Needs |
|---|---|---|
| `tests/unit` | Each part alone: settings, sessions with a fake clock, the prompt, the LLM client against canned responses, the turn loop and the endpoint with a scripted LLM | Nothing |
| `tests/integration/test_http_fake_llm.py` | The real service under uvicorn, over real HTTP, talking to a second server that stands in for the LLM: follow-ups, expiry, errors, timeouts, concurrent requests | Nothing |
| `tests/integration/test_http_reminders.py` | Reminders over real HTTP with a stand-in Home Assistant: announced on a puck, shown when there is none, kept across a restart, said late or missed after time off, retried while Home Assistant is down | Nothing |
| `tests/integration/test_reminder_tools.py` | The reminders tool server against the running service, and the whole chain from a request to a reminder with its room and puck | Nothing |
| `tests/integration/test_live_reminders.py` | Reminders asked for in plain words of the real LLM: the words and the moment each came out as | The LLM, as below |
| `tests/integration/test_live_llm.py` | The real service against the real LLM: a right answer, a follow-up that remembers, replies with no lists or markup, speed | The LLM in the settings, reachable; skipped with the reason if not |

Timings: `tests/unit/test_timings.py` uses a clock the test moves by hand, so
the numbers are exact; `tests/unit/test_cli.py` covers `jarvis ask`; and
`tests/integration/test_http_timings.py` runs `jarvis ask` against the real
service with a real tool server and reads the log line.

Tool calling has the same three groups: `tests/unit/test_tools.py`,
`test_turn_tools.py` and `test_tools_hardening.py`;
`tests/integration/test_http_tools.py`, which connects the real service to a
real MCP tool server over both stdio and HTTP, and
`test_tool_server_lifecycle.py`, which starts and stops real tool server
processes at awkward moments and checks none is left running; and
`tests/integration/test_live_tools.py`, where the real model has to use that
tool server to answer.

The first two run on every pull request. The live tests are opt-in because
they need a model; run them before merging anything that changes the prompt,
the LLM client or the turn loop.
