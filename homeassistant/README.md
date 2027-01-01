# The Jarvis agent for Home Assistant

A small Home Assistant integration. It adds **Jarvis** as a conversation
agent that a voice pipeline can use. What was said goes to the
[orchestrator](../orchestrator/README.md) with the room it came from, and what
the orchestrator answers is spoken. It does nothing else: the thinking is all
in the orchestrator.

```
custom_components/jarvis/    the integration
tests/                       its tests, against a real Home Assistant core
```

## Installing it

### With the platform in `deploy/`

Nothing to copy. `deploy/compose.yaml` mounts `custom_components/jarvis` from
this repo into Home Assistant, read-only, and `deploy/setup.sh` adds it:

```bash
cd orchestrator && uv run jarvis-orchestrator     # in one terminal; leave it running
cd deploy && ./setup.sh                           # in another
```

`setup.sh` checks that Home Assistant can reach the orchestrator, adds the
Jarvis agent, points the voice pipeline at it and asks a question through it.
The first run after this integration was added to the repo restarts Home
Assistant once, to pick up the new mount.

If the orchestrator is not running, `setup.sh` says so and has Home
Assistant ask Ollama directly, as before. Start the orchestrator and run
`setup.sh` again to switch over. `USE_ORCHESTRATOR=no ./setup.sh` switches
back; `USE_ORCHESTRATOR=yes` fails rather than fall back.

On Linux the orchestrator must listen on an address the Home Assistant
container can reach: set `ORCHESTRATOR_HOST=0.0.0.0` in `orchestrator/.env`,
or the Docker bridge address. On macOS and Windows the default is enough. If
the orchestrator is on another machine, set `ORCHESTRATOR_HOST_IP` in
`deploy/.env`.

### By hand, into any Home Assistant

1. Copy `custom_components/jarvis` into the `custom_components` directory
   next to Home Assistant's `configuration.yaml`, and restart Home Assistant.
2. **Settings > Devices & services > Add integration > Jarvis.** Give the
   orchestrator's address as Home Assistant sees it. The form is refused
   unless a Jarvis orchestrator answers there: its `/healthz` must name
   itself `jarvis-orchestrator`, so that what is said in the house is not
   sent to whatever else happens to be at the address.
3. **Settings > Voice assistants**, pick the assistant, and choose **Jarvis**
   as its conversation agent. Leave **Prefer handling commands locally** on.
4. Open Assist and type a question.

The address can be changed later: on the integration, **Reconfigure**.

## What it sends

One `POST /v1/converse` per thing said ([SPEC.md](../SPEC.md), 5.1):

| Field | Where it comes from |
|---|---|
| `text` | What was said or typed |
| `session_id` | Home Assistant's id for the conversation, so follow-ups reach the same conversation in the orchestrator. An id the orchestrator would not keep (blank, over 128 characters, or not proper text) is replaced by a fixed name made from it, and so is one that already looks like such a name |
| `room` | The name of the area the puck is in: its satellite entity's area, or else its device's. Left out when there is none, as for text typed into Assist in a browser, and when the name is over 100 characters |
| `satellite_id` | The puck's entity id. Left out when there is none |
| `language` | The pipeline's language |

The room is never taken from what was said. The orchestrator fills it into
tool calls itself.

If the orchestrator asks to keep listening (`continue_listening`), the puck
reopens its microphone for the answer, and Home Assistant gives that answer
straight to Jarvis without trying its own commands first: it is the answer
to a question Jarvis asked.

## Simple commands never get here

With **Prefer handling commands locally** on, which `setup.sh` sets, Home
Assistant tries every sentence against its own commands first. "Turn on the
kitchen light", "set a timer for five minutes" and "what time is it" are
handled there and this agent is not called. Only what Home Assistant does not
recognise comes to Jarvis. `setup.sh` asks "What time is it?" on every run and
says whether Home Assistant answered it itself.

## When the orchestrator does not answer

The agent says so aloud, so someone across the room knows it did not work,
and logs a warning with the kind of failure, never with what was said or
what came back. Nothing is retried. The same goes for an answer that is not
usable: not JSON, no reply in it, far too large, or not proper text.

| What happened | What is said |
|---|---|
| Cannot connect | Sorry, I can't reach my brain right now. |
| No answer within 125 seconds | Sorry, that took too long. Try again. |
| Every conversation slot is in use | Sorry, I'm busy right now. Try again in a moment. |
| The orchestrator cannot reach the LLM | Sorry, I can't think right now. Try again in a moment. |
| The LLM gave an error or nothing usable | Sorry, something went wrong. Try again. |
| What was said was too long | Sorry, that was too long for me. |

The orchestrator gives up on a turn after 120 seconds, so the agent's own
limit is only reached if the orchestrator stops answering altogether.

## Tests

The tests run the integration inside a real Home Assistant core, against a
real HTTP server standing in for the orchestrator. They need Python 3.14,
which `uv` fetches, and nothing else: no Docker, no Ollama.

```bash
cd homeassistant
uv run pytest
uv run ruff check . && uv run ruff format --check .
```

The whole path, with a real Home Assistant in Docker, a real orchestrator and
the real LLM, is tested by [`deploy/test-stack.sh`](../deploy/README.md).

The test harness is pinned to one Home Assistant release, which may be a
little behind the image in `deploy/.env.example`. `test-stack.sh` is what
checks the integration against the image actually used.
