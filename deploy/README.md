# Deploy: the platform

Brings up the services Jarvis reuses, so that a question typed into Home
Assistant gets an answer from a local model.

| Service | Runs | Port | What it does |
|---|---|---|---|
| Home Assistant | Docker | 8123 | Hub, voice pipeline, devices |
| Whisper (Wyoming) | Docker | 10300 | Speech-to-text |
| Piper (Wyoming) | Docker | 10200 | Text-to-speech |
| Ollama | Natively on the host | 11434 | Serves the LLM |

Ollama is not in the compose file because containers on a Mac cannot use the
GPU. It runs on the host and Home Assistant reaches it over the network.

No puck or microphone is needed. Everything here is checked by typing.

## Before you start

- Docker with Compose v2.
- [Ollama](https://ollama.com/download) installed and running.
- On Windows, Git Bash (it comes with Git) to run the scripts.

## New machine, the short way

```bash
cd deploy
./setup.sh
```

`setup.sh` does everything below. It is safe to run again; each part is
skipped when it is already done.

1. **Starts the services** (steps 1 to 3): checks Docker and Ollama, creates
   `.env` from `.env.example`, pulls the model, starts the containers and
   waits until they answer.
2. **Checks the network.** Each part is tested against the parts it talks to:
   the three published ports from this machine, and Ollama, Whisper and Piper
   from inside the Home Assistant container. An answer with an error status,
   such as Ollama's 403, counts as a failure.
   It also checks whether Home Assistant can reach the orchestrator. That
   one is allowed to be down.
3. **Configures Home Assistant** (steps 4 to 8) by running `configure-ha.py`
   inside the Home Assistant container: creates your account, adds Whisper,
   Piper and Ollama, builds the `Jarvis` voice pipeline, and asks it a
   question to prove the whole path works.

### The orchestrator

Questions are meant to go through the [orchestrator](../orchestrator/README.md),
which runs on its own, outside Docker:

```bash
cd ../orchestrator && uv run jarvis-orchestrator
```

When it is running, `setup.sh` adds the
[Jarvis agent](../homeassistant/README.md) to Home Assistant and makes it the
pipeline's conversation agent. The agent's code is mounted into the container
from `homeassistant/custom_components/jarvis` in this repo. The log says
`the answer came through the orchestrator`.

`setup.sh` also gives the orchestrator Home Assistant's tools, which is how
Jarvis switches devices:

- It adds Home Assistant's own tool server (the "Model Context Protocol
  Server" integration).
- It makes a long-lived access token named `Jarvis orchestrator` (a
  replacement has the time it was made after the name) and keeps it
  in `orchestrator/ha-token`, readable only by you and ignored by git. The
  token is never printed or logged. A later run keeps a token that still
  works and replaces one that does not. You can see and remove it in Home
  Assistant under your profile's Security tab; it lasts ten years.
- If there is no `orchestrator/tools.toml`, it writes one that connects the
  orchestrator to those tools and to its own reminders tool. One that exists
  is never changed: the log says what to add. Restart the orchestrator to
  pick the file up.
- The same address and token are what the orchestrator uses to deliver a
  reminder: spoken on a puck, or shown as a notification in Home Assistant.

The token lets its holder control the devices exposed to Assist as you. With
`USE_ORCHESTRATOR=no` none of this is done.

When it is not running, `setup.sh` says so and puts the pipeline on the
Ollama agent: Home Assistant asks the model directly and everything else
works as before. Start the orchestrator and run `setup.sh` again to switch.
A Jarvis agent added by an earlier run is kept, unused, and no agent is
removed by switching either way.

`setup.sh` only decides this when it runs. If the orchestrator stops while
the pipeline is on the Jarvis agent, Jarvis apologises aloud when asked
something, until the orchestrator is back or `setup.sh` is run again.

| | |
|---|---|
| Use the orchestrator if it answers (the default) | `./setup.sh` |
| Fail unless the orchestrator is used | `USE_ORCHESTRATOR=yes ./setup.sh` |
| Go back to asking Ollama directly | `USE_ORCHESTRATOR=no ./setup.sh` |

Home Assistant reaches the orchestrator as `orchestrator.internal`. That is
the machine running Docker unless `ORCHESTRATOR_HOST_IP` in `.env` names
another; `ORCHESTRATOR_PORT` is 8700 unless set. Both are optional. On Linux
the orchestrator must also listen beyond its own machine
(`ORCHESTRATOR_HOST=0.0.0.0` in `orchestrator/.env`, or the Docker bridge
address); on macOS and Windows the default is enough.

Every run also asks "What time is it?", which Home Assistant answers itself,
to check that simple commands are still handled before the agent is asked.

It asks once for the Home Assistant username and password you want. The
password goes straight to Home Assistant on the script's standard input; it
is not written to the log or any file, and not put on a command line. On a
machine that already has an account, give that account.

Other ways to run it:

| | |
|---|---|
| Unattended | With `HA_USERNAME` and `HA_PASSWORD` set in the environment |
| Services only, Home Assistant left alone | `SKIP_CONFIGURE=1 ./setup.sh`, or press Enter at the username |
| Wait longer on a slow network check | `CHECK_SECONDS=30 ./setup.sh` |

Run with no terminal, no account and no `SKIP_CONFIGURE`, it starts the
services and then fails, rather than report a half-finished setup as done.
For an unattended run, set the two variables from a secret store. Typing
`HA_PASSWORD=...` on the command line leaves the password in your shell
history.

Changing `OLLAMA_MODEL` in `.env` and running `setup.sh` again makes a new
conversation agent named after the model, points the pipeline at it and
removes the ones it made for earlier models.

Setup only ever removes agents it made itself. It writes down each one it
makes in `homeassistant/.jarvis-setup.json`, which moves with the rest of the
state. An agent that is not in that record is never removed, whatever it is
called: one you add by hand and name `Jarvis (...)` is named in the log and
left alone. If the record is deleted, the agent for the model in use is taken
as setup's own again on the next run and any others are left; if it cannot be
read, nothing is removed.

Before asking Home Assistant for a new agent, setup notes its name in the
record, so a run that stops between making the agent and writing it down is
put right by the next one.

### The log

Every line is printed with its time and appended to `deploy/setup.log`. Each
network check and each call to Home Assistant says what it tried, from where,
which address answered and how long it took. If a firewall or VLAN rule is in
the way, the failed check names the address and port that were blocked. Lines
from `configure-ha.py` carry the container's clock, which follows `TZ` in
`.env`.

### If you would rather not use the script

- **From another machine.** Bring an archive across and import it; see
  [Moving the setup between machines](#moving-the-setup-between-machines).
- **By hand.** Steps 1 to 8 below are what the script does.

`configure-ha.py` uses the calls Home Assistant's own pages make. They are not
a published interface, so after changing `HA_IMAGE` run the test below; it was
last checked against 2026.11.1.

### Testing the scripts

```bash
./test-stack.sh
```

This runs a second, throwaway stack as the Compose project `jarvis-test` on
its own ports, with a generated account, and puts all three scripts through
their paces: a fresh setup, running again, running after a restart, a wrong
password, a changed model, export, and import with and without `--force`. It
then starts a real orchestrator on its own port and checks the Jarvis agent
end to end: a typed question reaches the orchestrator, a question from a
device arrives with its room, a simple command never reaches it, and with
the orchestrator stopped the pipeline goes back to Ollama and returns when
it is started again. The real stack is not touched,
and the test stack and the orchestrator are removed at the end. It needs `uv`
as well as Docker and Ollama.

## 1. Configure

```bash
cd deploy
cp .env.example .env
```

The defaults work on a Mac with everything on one machine. Set `TZ` to your
timezone. Every address, port and image version is in `.env`; `compose.yaml`
hard-codes none of them.

## 2. Pull the model

```bash
ollama pull qwen3:8b
```

This is the `OLLAMA_MODEL` in `.env`: a 5.2 GB download that supports tool
calling and fits a 12 GB graphics card. It is a provisional choice; issue #7
picks the real one.

Check that Ollama answers and has the model:

```bash
curl http://localhost:11434/api/tags
```

## 3. Start the services

```bash
docker compose up -d
```

The first start downloads the images, then the Whisper model and the Piper
voice. Wait until Whisper and Piper report `healthy`:

```bash
docker compose ps
```

Do not restart the stack while they are still `starting`. See
[Troubleshooting](#troubleshooting) if Whisper keeps restarting.

## 4. Create your Home Assistant account

Open <http://localhost:8123> and follow the onboarding screens: create a user,
set a location, and finish. Skip any devices it offers to set up.

The demo devices are turned on by `homeassistant/configuration.yaml`, so the
Overview page already shows pretend lights, switches and a thermostat.

## 5. Add Whisper and Piper

In **Settings → Devices & services → Add integration**, search for
**Wyoming Protocol** and add it twice:

| | Host | Port |
|---|---|---|
| Whisper | `whisper` | `10300` |
| Piper | `piper` | `10200` |

These are the names and ports inside the Docker network, so they stay the same
whatever `WHISPER_PORT` and `PIPER_PORT` are set to in `.env`.

## 6. Add Ollama

1. **Settings → Devices & services → Add integration**, search for **Ollama**.
2. URL: `http://ollama.internal:11434`. Leave the API key empty.
3. Add a conversation agent and choose the model `qwen3:8b`.
4. Leave the context window at its default of 8192. A larger window uses more
   video memory: at 32768 this model takes about 10 GB.
5. Under **AI tools**, tick **Device control** if you want it to control the
   demo devices. Leave it unticked for plain conversation.

`ollama.internal` is a name the compose file gives the Home Assistant
container. Where it points is set by `OLLAMA_HOST_IP` in `.env`, so moving
Ollama to another machine does not change what is typed here.

## 7. Build the voice pipeline

1. **Settings → Voice assistants → Add assistant**.
2. Name: `Jarvis`. Language: English.
3. Conversation agent: the Ollama agent from step 6. To go through the
   orchestrator instead, add the Jarvis agent first
   ([homeassistant/README.md](../homeassistant/README.md)) and choose
   **Jarvis**.
4. Turn on **Prefer handling commands locally**.
5. Speech-to-text: **faster-whisper**.
6. Text-to-speech: **piper**, then pick the voice.
7. Create, then open the assistant's menu and choose **Set as preferred**.

## 8. Ask it something

Click the Assist icon at the top right of any Home Assistant page, check that
`Jarvis` is the selected assistant, and type:

- `What is the capital of France?` The answer comes from the model.
- `Turn on the kitchen lights` The demo light changes on the Overview page.

The first answer is slower while Ollama loads the model.

## Stopping and starting again

```bash
docker compose down      # stop; Home Assistant's state and the models are kept
docker compose up -d     # start again
```

Home Assistant's state lives in `deploy/homeassistant/`, which git ignores
apart from `configuration.yaml`. The Whisper and Piper downloads live in Docker
volumes.

## Moving the setup between machines

Everything set up in Home Assistant's pages (your account, the Whisper, Piper
and Ollama connections, the voice pipeline) lives in `deploy/homeassistant/`,
which git ignores. `setup.sh` can recreate all of that on a new machine, so
`move-state.sh` is for when there is more to keep: real devices, history, or
changes made in Home Assistant's pages.

On the machine that is already set up:

```bash
./move-state.sh export
```

This stops Home Assistant for a moment, writes
`jarvis-ha-state-<date>.tar.gz` and starts it again. Copy that file into
`deploy/` on the other machine, then there:

```bash
SKIP_CONFIGURE=1 ./setup.sh
./move-state.sh import jarvis-ha-state-<date>.tar.gz
```

Log in with the same account as on the first machine.

- **The archive holds your password hash and login tokens.** It is created
  readable by you alone, and git ignores any `.tar.gz` in `deploy/`. Keep it
  private and delete it once it is imported.
- **Nothing is replaced until the archive has unpacked in full** and been
  checked. A damaged or wrong file leaves the machine as it was.
- **Import refuses to replace a Home Assistant that has an account.** Add
  `--force` to replace it; the current setup is saved first as
  `jarvis-ha-state-replaced-<date>.tar.gz`. A blank one, as
  `SKIP_CONFIGURE=1 ./setup.sh` leaves it, is replaced without asking.
- **Both machines should run the same Home Assistant version**, which they do
  if `HA_IMAGE` in `.env` matches. Import warns when they differ.
- **Not carried across:** `.env`, which differs between machines, the
  Ollama model, which `setup.sh` pulls, and the orchestrator's token and
  `tools.toml`, which live in `orchestrator/`. Run `setup.sh` on the new
  machine after importing: it makes a new token there, and writes
  `tools.toml` if there is none.

## Moving to the PC

The PC is a machine with an RTX 3080 Ti (12 GB). The same compose file is
used; these are the differences.

| Setting | Mac | PC |
|---|---|---|
| `BIND_ADDRESS` | `127.0.0.1` | `0.0.0.0`, so pucks can reach Home Assistant |
| `OLLAMA_HOST_IP` | `host-gateway` | `host-gateway` if Ollama is on the PC, otherwise that machine's IP address |
| `WHISPER_MODEL` | `base-int8` | A larger model once Whisper has the GPU |
| `WHISPER_IMAGE` | Published CPU image | A GPU image you build yourself; see below |

- **Ollama on Linux listens only on its own machine by default.** Containers
  reach it from Docker's network, so set `OLLAMA_HOST=0.0.0.0` in Ollama's
  service environment and restart it. Docker Desktop on macOS and Windows does
  not need this.
- **Whisper on the GPU.** The published `rhasspy/wyoming-whisper` image is
  CPU-only. The GPU image is built from `Dockerfile.gpu` in
  [wyoming-faster-whisper](https://github.com/OHF-Voice/wyoming-faster-whisper)
  and needs the NVIDIA Container Toolkit. Giving the container the GPU is one
  extra line in `compose.yaml` (`gpus: all` on the `whisper` service). This is
  not set up yet; the CPU image works on the PC meanwhile.
- **Moving one part.** The model can stay on the Mac while the rest runs on
  the PC: set `OLLAMA_HOST_IP` on the PC to the Mac's IP address and make the
  Mac's Ollama listen on the network (`OLLAMA_HOST=0.0.0.0`).

## Troubleshooting

**Whisper keeps restarting with `Unable to open file 'model.bin'`.** Its first
model download was interrupted. Remove the half-finished download and start
again:

```bash
docker compose rm -sf whisper
docker volume rm jarvis_whisper-data
docker compose up -d
```

**The Ollama integration cannot connect.** Check from inside the container:

```bash
docker compose exec homeassistant curl http://ollama.internal:11434/api/version
```

No reply means Ollama is not running or, on Linux, is listening only on its
own machine. A `403` means the URL used a name Ollama does not accept; use
`ollama.internal` exactly.

**A port is already in use.** Change `HA_PORT`, `WHISPER_PORT` or `PIPER_PORT`
in `.env` and run `docker compose up -d` again.
