# Jarvis

A self-hosted voice assistant for the house. You talk to a small puck in each
room; an always-on PC transcribes what you said, runs a local LLM that can call
tools, and speaks the answer back in the room you asked from.

**Status: early build.** The platform runs on a development Mac: Home
Assistant, Whisper, Piper and a local LLM, set up by one command, answer a
typed question. The orchestrator is built: it answers a question through the
LLM, keeps a short conversation, and calls tools. Home Assistant sends it typed
questions, and Home Assistant's own tools are connected to it, so a typed
request switches a light. The room hardware, reminders and music are designed
but not built.

```bash
cd deploy && ./setup.sh
```

- [deploy/README.md](deploy/README.md) is how to bring the platform up on a machine.
- [FEATURES.md](FEATURES.md) is the map of what is being built and in what order.
- [SPEC.md](SPEC.md) is the specification: goals, components, interfaces, build phases and open questions.
- [The docs site](https://magna-nz.github.io/jarvis/) has the diagrams and a walkthrough of how a request moves through the system.

## The shape of it

| Part | What it does | Runs on |
|---|---|---|
| Voice PE puck, one per room | Microphones, wake word, echo cancellation, speaker output | The puck |
| Home Assistant | Manages the pucks, routes audio, controls devices, hosts Music Assistant | PC |
| Whisper and Piper | Speech-to-text and text-to-speech | PC |
| Orchestrator | The brain: takes the transcribed text, runs the LLM and its tools, returns a reply | PC |
| Ollama | Serves the local LLM behind an OpenAI-compatible endpoint | PC now, Mac later |
| Tool servers (MCP) | One per capability: devices, music, timers | PC |

"PC" is where each part is headed. Until that machine is set up, all of it
runs on the development Mac.

The orchestrator, the tool servers and the small agent that connects Home
Assistant to the orchestrator are the code this repo holds: the orchestrator
is in [orchestrator/](orchestrator/README.md) and the agent in
[homeassistant/](homeassistant/README.md). The rest is existing open-source
software, configured by [deploy/](deploy/README.md).
