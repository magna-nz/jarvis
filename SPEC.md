# Jarvis specification

Status: draft. The platform, the orchestrator (with tool calling and
per-request timings) and the Jarvis agent that connects Home Assistant to it
are built; the rest is design. Items marked **(verify)** are assumptions that
have not been tested and are tracked in [Open questions](#11-open-questions).

## 1. Summary

Jarvis is a self-hosted voice assistant for one household. A small microphone
puck sits in each room. When it hears the wake word it streams audio to an
always-on PC, which transcribes it, hands the text to a local LLM that can call
tools, and speaks the reply back through the puck in the room the request came
from.

The system reuses existing open-source parts for everything that is already a
solved problem (far-field audio, wake word, speech-to-text, text-to-speech,
device control). The code written for this project is the **orchestrator** (the
brain that runs the LLM and its tools) and the **tool servers** it calls.

## 2. Goals and non-goals

### Goals

1. Ask a question from anywhere in a room and get a spoken answer.
2. Set timers and have them ring in the room they were set from.
3. Control smart-home devices by voice.
4. Play music from Spotify through speakers in the room.
5. Add a new capability by adding a tool server, without changing the orchestrator.
6. Run entirely on the local network. No cloud service is needed for the core loop.
7. Move the LLM, or the whole stack, from the PC to a Mac by changing configuration.

### Non-goals, for now

- Building custom microphone hardware or firmware.
- A phone app. A push-to-talk app is a possible later addition.
- Recognising who is speaking.
- Access from outside the home network.
- Conversations that continue without the wake word.

## 3. Decisions made

| Decision | Choice | Why |
|---|---|---|
| Room hardware | Home Assistant Voice PE, one per room | Solves far-field microphones, wake word and echo cancellation in one device, with no Raspberry Pi per room |
| Hub | Home Assistant, used as plumbing | The pucks are built to talk to it, and it already integrates Tapo and most other devices |
| Brain | Own orchestrator service | This is the part worth owning: prompts, tools, memory, behaviour |
| Tools | MCP servers | A standard contract; Home Assistant already ships an MCP server |
| LLM serving | Ollama, behind an OpenAI-compatible endpoint | Runs on both the PC and the Mac; the orchestrator does not care which |
| Model | `qwen3:8b`, with thinking off | Measured, not guessed: 98% of sixty real requests right at a median of 1.4 seconds, the fastest of the accurate ones. See [5.2](#52-orchestrator-to-llm) |
| Server | PC with an RTX 3080 Ti (12 GB), on 24/7 | Fast enough for speech and an 8–12B model together |
| Music | Music Assistant with Spotify, played through the puck's 3.5mm output | Audio the puck plays is audio it can cancel, so it still hears "stop" |

## 4. Architecture

### 4.1 Components

| Component | Responsibility | Built or reused |
|---|---|---|
| Voice PE puck | Wake word, microphones, echo cancellation, audio out | Reused |
| Home Assistant | Puck management, the voice pipeline, device integrations, announcements | Reused |
| Whisper (Wyoming) | Speech-to-text | Reused |
| Piper (Wyoming) | Text-to-speech | Reused |
| Jarvis conversation agent | Thin Home Assistant integration that forwards transcribed text to the orchestrator | **Built** (small) |
| Orchestrator | Turn loop: context, LLM calls, tool calls, reply. Owns reminders and other scheduled speech | **Built** |
| Ollama | Serves the LLM | Reused |
| Tool servers | One per capability, speaking MCP | Mix: Home Assistant's is reused, others **built** |
| Music Assistant | Streams Spotify to players | Reused |

### 4.2 One turn

1. The puck matches the wake word locally and starts streaming audio to Home Assistant.
2. Home Assistant sends the audio to Whisper and gets text back.
3. Home Assistant first tries its built-in intents ("prefer handling commands locally"). Timers and simple commands stop here.
4. Anything else goes to the Jarvis conversation agent, which posts the text, the room and a session id to the orchestrator.
5. The orchestrator builds the prompt, calls the LLM with the list of available tools, runs any tool calls it asks for, and loops until the LLM produces a reply.
6. The reply text returns to Home Assistant, which sends it to Piper and plays the audio on the puck.

### 4.3 Proposed repository layout

```
jarvis/
  orchestrator/                 the brain
  tools/                        one folder per MCP tool server
  homeassistant/
    custom_components/jarvis/   the thin conversation agent
  deploy/                       compose files and example config
  docs/                         the GitHub Pages site
  SPEC.md
```

## 5. Interfaces

### 5.1 Home Assistant to orchestrator

One HTTP endpoint. Home Assistant calls it once per utterance.

`POST /v1/converse`

```json
{
  "text": "what's the weather doing tomorrow",
  "session_id": "01JCX4...",
  "satellite_id": "assist_satellite.kitchen",
  "room": "kitchen",
  "language": "en"
}
```

Response:

```json
{
  "reply": "Showers in the morning, clearing by lunch.",
  "session_id": "01JCX4...",
  "continue_listening": false,
  "timings": { "total_ms": 912, "llm_ms": 850, "tool_ms": 41 }
}
```

`timings` says where the time went, in milliseconds. It is for whoever is
measuring; nothing acts on it.

Only `text` is required. A request without a `session_id` starts a conversation
and the response carries the id to send next time. Sessions live in memory and
are forgotten after five minutes without a request (`SESSION_IDLE_SECONDS`).

A request that is not valid gets a 422 and the LLM is not called. If the LLM
cannot be reached or does not answer in time the response is a 503; if it
answers with an error or nothing usable, a 502. A 503 is also the answer when
every conversation allowed is in the middle of a turn. Every error carries
`{"error": "<code>", "message": "<what happened>"}`, and a failed turn is not
added to the conversation, so the same thing can be asked again. If a tool had
already acted before the turn failed, asking again acts again.

A caller that stops waiting, by closing the connection or timing out,
cancels its turn: the LLM is not asked again, and nothing is added to the
conversation, since an answer nobody heard is not part of it. What a tool
had already done stays done. The log says that the caller gave up, after
how long, what the turn was doing, and which tools had run.

The orchestrator sends the API's standard `reasoning_effort` field, set to
`none` by default, so that a reasoning model does not think before a spoken
reply. On `qwen3:8b` that is the difference between under one second and over
five for a one-sentence answer.

- `session_id` ties follow-up utterances to the same conversation. The orchestrator expires a session after a short idle period.
- `room` and `satellite_id` come from Home Assistant, never from the LLM. The room is the name of the area the puck is in, as Home Assistant spells it ("Kitchen"): the area of the puck's satellite entity, or else of its device. Text typed into Assist in a browser comes from no device and has no room.
- The Jarvis agent sends Home Assistant's own conversation id as the `session_id`, so the two agree on what a conversation is.
- `GET /healthz` answers `{"status": "ok", "service": "jarvis-orchestrator", ...}`. The agent's setup form accepts an address only if that is what answers there.
- When the orchestrator does not answer, or answers with an error, the agent says a short apology aloud and logs the reason. It does not retry and does not fall back to another agent.
- `continue_listening` asks the puck to reopen the microphone for an answer to a question Jarvis just asked.
- A streaming variant of this endpoint is expected later so that speech can start before the full reply exists **(verify)**.

### 5.2 Orchestrator to LLM

The OpenAI-compatible chat completions API with tool calling, at a base URL
from configuration. Ollama provides this on both the PC and the Mac. Nothing in
the orchestrator may depend on Ollama-specific behaviour.

**The model is `qwen3:8b` with thinking off.** It was chosen by putting the
same sixty requests (devices, device state, reminders and plain questions)
to each candidate three times through a real orchestrator, and judging each
by what happened to the house and the reminders rather than by what the
model said. `orchestrator/evals` holds the requests, the runner and every
result.

| Model | Thinking | Runs right | Requests always right | Median | 90% under |
|---|---|---|---|---|---|
| `gemma4:12b` | off | 97% | 58 of 60 | 2.3 s | 6.6 s |
| **`qwen3:8b`** | **off** | **98%** | **58 of 60** | **1.4 s** | **1.8 s** |
| `qwen3:8b` | low | 96% | 56 of 60 | 8.1 s | 21.3 s |
| `qwen3:14b` | off | 91% | 53 of 60 | 2.5 s | 3.2 s |
| `qwen3.5:4b` | low | 82% | 38 of 60 | 6.3 s | 13.2 s |
| `qwen3.5:4b` | off | 70% | 30 of 60 | 1.5 s | 2.4 s |
| `mistral-nemo:12b` | off | 61% | 22 of 60 | 1.5 s | 2.2 s |
| `qwen3.5:9b` | low | 59% | 23 of 60 | 6.8 s | 16.9 s |
| `qwen3.5:9b` | off | 31% | 12 of 60 | 0.6 s | 2.1 s |

When the models were compared `gemma4:12b` was the more accurate: eight
more runs right out of 180, and it got every reminder and every plain
question right. `qwen3:8b` with thinking
off is chosen all the same, for three reasons. It answers in a little over
half the time, and the slowest tenth of its answers take two seconds where
`gemma4:12b`'s take over six, which is most of the [latency target](#7-latency)
before any speech. It is 5 GB where `gemma4:12b` is 8 GB, and the model has
to share 12 GB with Whisper. And what it gets wrong can be put right outside
the model, while a slow model stays slow. `gemma4:12b` is the one to move to
if accuracy comes to matter more than a second: changing `LLM_MODEL` is the
whole change. Thinking bought `qwen3:8b` three points for six times the wait.

That is what happened. In the comparison the chosen model got 93% of runs
right, and never "in an hour and a half" (it made no reminder) or "quarter
to nine" (it set 9:45). The reminders tool now takes both as said
([6.3](#63-reminders)), and the model's row in the table is from a run after
that change and the one to device control below: 98%, a point above
`gemma4:12b`'s. The other rows are from before it,
so their reminders are not comparable; four of those models are no longer
installed to run again.

What the chosen model still gets wrong most times: "how do I boil an egg"
(it says it cannot help). Two times in three it answers seven
times eight with a Chinese numeral. Asked for "the ceiling
lights" from a room that has other lights, it and most of the others
sometimes switched that room's instead, and `gemma4:12b` always did; the
orchestrator now calls the device that was named ([6.4](#64-device-control)).
`gemma4:12b`'s
own fault is the worse kind: told "I think I left the kitchen lights on", it
turned them off unasked two times in three.

Three things to hold against the numbers. The prompt and the orchestrator's
corrections were written while testing on `qwen3:8b`, which favours it. The
times come from a Mac that was doing other work, so they compare the models
with each other and say little about the PC. And three runs of sixty
requests cannot separate models a few points apart.

### 5.3 Orchestrator to tools

The orchestrator is an MCP client. At start it connects to every tool server
listed in configuration, reads their tool lists, and offers those tools to the
LLM.

The configuration is `orchestrator/tools.toml`, one `[servers.<name>]` section
per server: either a `command` to run, spoken to over stdio, or a `url` called
over streamable HTTP, with `token_env` naming the environment variable that
holds its token or `token_file` the file. `only` limits which of a server's
tools are offered. Each tool is offered to the LLM as `<server>__<tool>`,
written in letters, digits and single underscores, because a model and the
server in front of it can silently lose a call to a tool named any other way.

- A server that cannot be reached is skipped and tried again on an interval. It
  costs its own tools and nothing else, at start or later.
- A request may make at most five tool calls (`MAX_TOOL_CALLS_PER_TURN`). Then
  the tools are withdrawn and the LLM must answer.
- One tool call may take ten seconds (`TOOL_TIMEOUT_SECONDS`), and one whole
  request two minutes (`TURN_TIMEOUT_SECONDS`).
- Only tools offered at the start of a request can be called in it.
- A tool server started as a process does not inherit the orchestrator's
  environment, and a server's address may not carry credentials. It is told
  where the orchestrator listens (`JARVIS_URL`) and its time zone (`TZ`). One
  of the orchestrator's own, named `jarvis-tool-...`, is run from where it is
  installed beside the orchestrator.
- Tool results are untrusted text. The prompt tells the LLM not to take
  instructions from them, which reduces the risk and does not remove it: a tool
  server is trusted to the extent of everything the other tools can do.
- Only the words of a conversation are remembered between turns, not the tool
  calls.

Rules for tool servers:

1. One server per capability, runnable and testable on its own.
2. Tool names and descriptions are written for the LLM: short, concrete, one job each.
3. A tool that acts in a room takes a `room` argument. The orchestrator fills it from the request context; the LLM is not asked to guess it. The argument is removed from what the LLM is shown, and a value the LLM supplies anyway is discarded.
4. A tool returns a short result the LLM can turn into speech. It does not return audio.
5. A failing tool returns an error message, and the orchestrator lets the LLM explain the failure aloud. The same goes for an unknown tool, bad arguments, a tool that is too slow and a server that has gone away.

Home Assistant's tools are the exception to rule 3: they are not ours to
shape. They find a device by `name`, `area` and `domain`, so the room cannot
be filled in for them. The prompt tells the LLM to pass the room the request
came from as the area when the person names none. That is a request to the
model, measured by live tests, not a guarantee. Two mistakes a small model
keeps making with such tools are corrected by the orchestrator itself, for
any tool that takes `name`, `area` and `domain` and no `room`: a word for a kind of thing
passed as a name ("Lamp") becomes the lights in the area given or the
request's room, and a call with a name and an area that the server answers with an error is made
once more without the area. An area is never tried alone. The orchestrator connects to
`/api/mcp/assist`, which offers only the devices exposed to Assist, with a
long-lived token `deploy/setup.sh` makes for it, and offers the LLM a short
list of those tools: every tool offered lengthens every prompt.

Initial tool servers:

| Server | Tools | Source |
|---|---|---|
| `home-assistant` | Device control and state | Home Assistant's MCP Server integration. Connected |
| `music` | Play, pause, skip, volume, by room | Built; calls Music Assistant through Home Assistant |
| `reminders` | Create, list and cancel reminders | Built: `jarvis-tool-reminders`, part of the orchestrator's package. It calls the interface in 5.5 |

### 5.4 Orchestrator to a room

Speech that is not a reply to a request (a reminder firing, a long-running task
finishing) is pushed. The orchestrator calls Home Assistant's
`assist_satellite.announce` action with the target puck and the text. Home
Assistant synthesises it and plays it in that room.

This is the only path by which the server starts speaking on its own.

The puck is the one the request came from. When a reminder has no puck (it
was typed), or the announcement fails, it is shown as a notification in Home
Assistant instead. The orchestrator first asks Home Assistant for the puck's
state, because an announcement for a puck that is switched off or gone is
answered as done, having said nothing. The orchestrator reaches Home Assistant at `HA_URL` with
the token in `HA_TOKEN_FILE`. With no `HA_URL` it uses the address and token
file of the `home-assistant` tool server, so the tool list `deploy/setup.sh`
writes is enough. With neither, a reminder that fires is only written to the
log. Built and tested against a stand-in for Home Assistant;
not yet heard on a puck.

### 5.5 Reminders over HTTP

The reminders the orchestrator keeps are reached over the same local service.
The `reminders` tool server calls this, and it can be used by hand.

| Call | Does |
|---|---|
| `POST /v1/reminders` | Makes one from `text` and `due`, a moment with its offset from UTC. `room` and `satellite_id` are optional. Answers 201 with the reminder |
| `GET /v1/reminders` | Lists those waiting, soonest first. `?state=` takes `pending`, `delivered`, `missed`, `cancelled` or `all` |
| `DELETE /v1/reminders/<id>` | Cancels one that is waiting. 404 if there is none, 409 if it is no longer waiting |

A reminder that cannot be made (no words, over 200 characters, a time that
has passed or is more than a year ahead, or too many waiting already) gets a
422 whose message can be said aloud.

## 6. Behaviours

### 6.1 Questions

Answered by the LLM from its own knowledge. Replies are written for the ear:
one or two sentences, no lists, no markup.

### 6.2 Timers

Handled by Home Assistant's built-in intents before the orchestrator is
involved. The timer runs on the puck that heard the request and rings there.
This needs no code.

### 6.3 Reminders

Owned by the orchestrator, because they carry text and can outlive a puck
restart. Stored on disk, fired through the announce path in 5.4.

- A reminder is a few words, a moment, and the room and puck it was asked
  from. It is written to a SQLite file (`REMINDERS_FILE`) before the request
  that made it is answered, so one made before a restart fires after it.
- The scheduler sleeps until the next one is due, and never longer than
  thirty seconds, so a computer that was asleep notices what it slept through.
- Fired on time, it is said as "Reminder: ring Mum." More than a minute late,
  it says when it was due: "A reminder that was due at 6 PM: ring Mum."
- **Missed while off.** One found up to an hour after its time
  (`REMINDER_LATE_SECONDS`) is still delivered, with the late wording. One
  found later than that is recorded as missed and never spoken: the moment has
  gone. Missed reminders can be listed.
- A delivery that fails is tried again every thirty seconds
  (`REMINDER_RETRY_SECONDS`) until that same hour is up, then it is missed.
- It is delivered at least once. If the orchestrator stops between speaking a
  reminder and recording that it did, it is spoken again at the next start.
- One failed delivery does not hold up the others, and a reminder cancelled
  while another is being spoken is not said.
- Each reminder that fires or is missed writes one `reminder {...}` log line,
  without its words: they may have been spoken in a room. When the log is the
  only delivery, the words are written as a warning before the reminder is
  recorded as delivered.
- Reminders due together are delivered one after another. After a long time
  off with very many due, the last may pass the hour and be missed.
- **Understanding "at six".** The LLM is not asked to do arithmetic with
  dates. It passes the time and the day as they were said, and the
  `reminders` tool server works out the moment and says it back, so a wrong
  one is heard. A time with no am or pm is the next time the clock shows it:
  "at six" said at 2 PM is 6 PM today, said at 8 PM it is 6 AM tomorrow. On
  another day it is the one in waking hours: one to six is the afternoon,
  seven to eleven the morning. A day with no time is 9 AM. No time at all
  sets nothing, and Jarvis asks.
- **"In an hour and a half".** A length of time is passed as it was said
  too, and the tool server counts the minutes: asked to do it, the model
  made an hour and a half 108 minutes, 180 and 1080. A time of day the model
  sends along with it is not used.
- Two habits of a small model are allowed for, both measured: it names
  today's weekday when no day was said, so today's name is read as no day;
  and given no time it passes the time it is now, so a time within a minute
  of now is refused as no time.
- Cancelling is by the words of the reminder. Exactly one waiting reminder
  must have every word asked for; otherwise nothing is cancelled. Only "all"
  or "every" cancels them all.
- "In twenty minutes" is that long from the instant it was said, whatever the
  clock does meanwhile. A time on the clock is that time on the day's own
  clock.
- The reminder's room is the request's, filled in as for any tool (5.3). Its
  puck is the one last heard from in that room: the orchestrator remembers
  the `satellite_id` of each room's latest request.

### 6.4 Device control

The LLM calls a tool on the `home-assistant` server. "The lamp" is resolved
using the room the request came from.

The orchestrator knows what the devices are called: each one's name, area
and kind, read from Home Assistant's `GetLiveContext` tool in the background
every five minutes. Home Assistant's tools find a device by its exact name or
by area and kind, and a small model sends "the ceiling lights" as the lights
in an area called Ceiling. When no area has that name and exactly one device
of that kind has a name starting with it, the orchestrator names that device
in the call. The same list puts right a call for the wrong room: "put the
ceiling lights on", said in the bedroom, is sent as the lights in the
Bedroom. When a call names no device and is for the room the request came
from, and what was said holds the whole name of exactly one device and
nothing else but the words of asking for it ("turn", "the", "on",
"please"), that device is called, wherever it is. Any other word leaves the
call as it came: it may name another thing, a place, or what to leave
alone. The list is not given to the LLM: measured, it made the model
pick devices off the list for plain requests like "the lamp".

### 6.5 Music

The LLM calls the `music` tool with a query and the room. The tool asks Music
Assistant to play it on that room's player, which is the puck with a powered
speaker on its 3.5mm output **(verify)**. Audio never passes through the
orchestrator or the LLM.

## 7. Latency

Target: under 2 seconds from the end of speech to the first spoken word. These
are targets to measure against, not measurements.

| Stage | Budget |
|---|---|
| Detecting the end of speech | 0.5–0.7 s |
| Speech-to-text | 0.3 s |
| LLM, to the end of the first sentence | 0.5–0.8 s |
| Text-to-speech, to first audio | 0.2 s |

Every turn is logged with per-stage timings from the first day, so regressions
are visible. The orchestrator writes one line per request it takes on, as JSON: the
outcome, the total, the time spent waiting for an earlier request in the same
conversation, the time in the LLM and how many times it was asked, and each
tool call with its name, its time and whether it worked. A failed request is
logged too. What was said and what was answered are never logged, only their
lengths. The same totals come back in the response, and `jarvis ask` prints
them, so a request can be timed from a terminal without Home Assistant.

These are the orchestrator's own stages. Speech-to-text, text-to-speech and the
end of speech happen in Home Assistant and on the puck, and are measured there
once there is a puck.

## 8. Deployment and portability

Everything runs on the PC to begin with. Each part is a network service with
its own address, so moving a part means changing a host name.

| Service | Default port | Notes |
|---|---|---|
| Home Assistant | 8123 | |
| Whisper (Wyoming) | 10300 | Uses the GPU |
| Piper (Wyoming) | 10200 | |
| Ollama | 11434 | Uses the GPU |
| Orchestrator | 8700 | Runs natively with `uv`. Home Assistant reaches it as `orchestrator.internal`, which `deploy/compose.yaml` points at the machine running Docker unless `ORCHESTRATOR_HOST_IP` says otherwise |
| Music Assistant | 8095 | |

Every address, port and image version is in `deploy/.env`. Home Assistant
reaches Ollama by the name `ollama.internal`, which the compose file points at
whatever `OLLAMA_HOST_IP` says, so moving Ollama changes one line there and one,
`LLM_BASE_URL`, in the orchestrator's own configuration. The name has
to end in `.internal`: an Ollama listening only on its own machine refuses
requests addressed to a name it does not recognise.

Slice 1 is built on the Mac first, with Home Assistant, Whisper and Piper in
containers and Ollama native. See `deploy/README.md`.

Moving to the Mac:

- Containers on macOS cannot use the GPU. Ollama runs natively there. Whisper runs in its container on the CPU, which is enough while input is typed; run it natively if spoken latency needs it. Everything else can stay in containers.
- Parts can move one at a time. The LLM on the Mac with speech still on the PC is a valid arrangement.
- The pucks only know Home Assistant's address and are unaffected.

## 9. Hardware per room

| Item | Purpose |
|---|---|
| Home Assistant Voice PE | Microphones, wake word, echo cancellation |
| Powered speaker with a 3.5mm input | Replies and music, at a quality the puck's own speaker cannot manage |
| USB power | For the puck |

No add-ons (Home Assistant Green, Zigbee or Z-Wave radios) are needed.

## 10. Build phases

These phases were the first plan. The work is now built in the slices listed
in [FEATURES.md](FEATURES.md), which put everything that needs no hardware
first; the phases are kept for what each stage is for.

Each phase ends with something that works and can be lived with.

| Phase | What gets built | Done when |
|---|---|---|
| 0. Bench | Home Assistant, Whisper, Piper and Ollama running on the PC, tested from a browser | A typed and a spoken question both get a spoken answer |
| 1. One room | One puck on the stock pipeline with local intent handling | Questions and timers work from across the room |
| 2. Own brain | The orchestrator and the conversation agent; the `home-assistant` tool server connected | A device can be controlled by voice through the orchestrator, with timings logged |
| 3. Music | Music Assistant, Spotify, the `music` tool, a powered speaker | "Play some jazz" plays in the room, and "stop" is heard over it |
| 4. Whole house | More pucks; reminders and announcements | A reminder set in one room can be delivered in another |
| 5. Later | Mac migration, memory across conversations, a push-to-talk phone app | To be specified |

## 11. Open questions

1. **Echo cancellation on the 3.5mm output.** Does the puck still hear the wake word with music playing loudly through an external speaker? Test with the first puck before buying more speakers.
2. **Music Assistant targeting the puck.** Confirm the Voice PE works as a Music Assistant player, including ducking the music while Jarvis speaks.
3. **Streaming replies.** Can a custom conversation agent stream partial text into Home Assistant's text-to-speech, or does the reply have to be complete first? This decides whether the latency target is reachable for long answers.
4. ~~**Which model.**~~ Decided: `qwen3:8b` with thinking off, from sixty real requests put to six models. See [5.2](#52-orchestrator-to-llm).
5. ~~**Orchestrator language.**~~ Decided: Python, with FastAPI. The conversation agent must be Python anyway, and the MCP client library is best supported there.
6. **Spotify access.** Premium is required for playback control, and Spotify's developer terms have tightened. Check what Music Assistant needs at the time.
7. **PC operating system.** Windows with WSL2 or Linux changes how the GPU reaches the containers.
8. **Knowledge beyond the model.** Weather, news and "what's on my calendar" each need a tool. Which come first?

## 12. Risks

| Risk | Effect | Mitigation |
|---|---|---|
| Small models call tools unreliably | Wrong or missing actions | Keep tools few and sharply described; let Home Assistant handle common commands locally; evaluate models against real requests |
| Latency above target | Feels slow, gets abandoned | Per-stage timing from day one; streaming; a smaller model for simple turns |
| Wake word misses over music | "Stop" is not heard | Route music through the puck; test early (question 1) |
| The PC is off or busy gaming | The assistant is down or slow | Accept for now; the Mac migration path exists for this |
