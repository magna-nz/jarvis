# Orchestrator

The brain: it takes what was said, asks the LLM, and returns what to say.
[SPEC.md](../SPEC.md) sections 4.2 and 5.1 are the design.

This is the core only. It answers plain questions. Calling tools, the Home
Assistant agent that sends it requests, and per-turn timings are the next
components.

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
curl -s localhost:8700/v1/converse -H 'content-type: application/json' -d '{"text": "What is the capital of France?", "room": "kitchen"}'
```

```json
{"reply": "The capital of France is Paris.", "session_id": "5b1c…", "continue_listening": false}
```

Send the `session_id` back with the next request to continue the same
conversation. A conversation is forgotten after five minutes with no request.

## The endpoint

`POST /v1/converse`

| Field | | |
|---|---|---|
| `text` | required | What was said. |
| `session_id` | optional | Continues a conversation. One is made if absent. |
| `room` | optional | Where the request came from. Given to the LLM as context. |
| `satellite_id` | optional | The puck. Accepted; not used until reminders need it. |
| `language` | optional | Accepted; the LLM replies in the language it is spoken to. |

| Status | Meaning |
|---|---|
| 200 | `reply`, `session_id`, `continue_listening` |
| 422 | The request was not valid; the LLM was not called. |
| 502 | The LLM answered, but with an error or nothing usable. |
| 503 | The LLM could not be reached, or did not answer in time. |

A 503 is also the answer when every conversation allowed is in the middle of
a turn (`"error": "busy"`).

Every error, 422 included, carries
`{"error": "<code>", "message": "<what happened>"}`. A failed turn
is not added to the conversation, so the same question can simply be asked
again.

`GET /healthz` says the service is up. It does not call the LLM.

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
| `LLM_TIMEOUT_SECONDS` | `60` | |
| `LLM_REASONING_EFFORT` | `none` | See below |
| `SESSION_IDLE_SECONDS` | `300` | |
| `SESSION_MAX_EXCHANGES` | `10` | Past exchanges sent to the LLM |
| `SESSION_MAX_COUNT` | `1000` | Conversations held at once; the longest idle is dropped to make room |
| `MAX_TEXT_LENGTH` | `2000` | Longest `text` accepted, in characters |

`LLM_TIMEOUT_SECONDS` is a limit on the whole answer, not on each read.

The platform's `deploy/.env` and this configuration are separate. Moving the
model to another machine means changing `OLLAMA_HOST_IP` there for Home
Assistant **and** `LLM_BASE_URL` here.

**Reasoning is off by default.** `qwen3` thinks before it answers unless told
not to. Measured here, a one-sentence answer takes about 0.8 seconds with
`LLM_REASONING_EFFORT=none` and over 5 seconds without it. The setting is the
API's standard `reasoning_effort` field, not something specific to Ollama. Set
it to empty to send nothing, for a server that rejects the field.

## Tests

```bash
uv run pytest                  # unit and integration tests; nothing else needed
uv run pytest tests/unit       # unit tests only, about two seconds
uv run pytest -m live          # against the real LLM; needs Ollama running
uv run ruff check . && uv run ruff format --check .
```

| Group | What it checks | Needs |
|---|---|---|
| `tests/unit` | Each part alone: settings, sessions with a fake clock, the prompt, the LLM client against canned responses, the turn loop and the endpoint with a scripted LLM | Nothing |
| `tests/integration/test_http_fake_llm.py` | The real service under uvicorn, over real HTTP, talking to a second server that stands in for the LLM: follow-ups, expiry, errors, timeouts, concurrent requests | Nothing |
| `tests/integration/test_live_llm.py` | The real service against the real LLM: a right answer, a follow-up that remembers, replies with no lists or markup, speed | The LLM in the settings, reachable; skipped with the reason if not |

The first two run on every pull request. The live tests are opt-in because
they need a model; run them before merging anything that changes the prompt,
the LLM client or the turn loop.
