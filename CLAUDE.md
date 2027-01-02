# Jarvis

A self-hosted voice assistant. [SPEC.md](SPEC.md) is the design.
[FEATURES.md](FEATURES.md) is the map of what is being built. The work itself
is tracked in GitHub issues on `magna-nz/jarvis`.

## How work is tracked

- **Parent issues** are components (`component` label, C1–C9) and features (`feature` label, F1–F11). Each has a "done when" line.
- **Sub-issues** (`task` label) are the sub-work under a parent.
- **Milestones** are slices. One slice is built at a time, in milestone order.
- `needs-puck`, `needs-speaker` and `blocked-question` mark work that cannot be finished yet.

Sub-work lives only in the issues. Do not copy checklists into `FEATURES.md`.

## "Work on the next item"

1. Find the current slice: the lowest-numbered milestone with open issues.
2. Find the next parent: the lowest-numbered open `component` or `feature` issue that has open sub-issues in that slice.
3. The item is all of that parent's open sub-issues in the current slice. Skip any labelled `needs-puck`, `needs-speaker` or `blocked-question`, and say which were skipped.
4. Read the parent, its sub-issues and the matching section of `SPEC.md` before planning.
5. State the plan and wait for approval before starting.

If asked for a single issue by number, do only that one.

Useful commands:

```bash
gh api repos/magna-nz/jarvis/milestones --jq '.[] | "\(.number) \(.title): \(.open_issues) open"'
gh issue list --milestone "Slice 1: Typed end to end" --label task --state open --limit 100
gh api repos/magna-nz/jarvis/issues/<parent>/sub_issues --jq '.[] | "\(.number) \(.state) \(.title)"'
```

## Finishing an item

- One branch and one pull request per item. Never commit to `main`.
- The pull request body lists `Closes #N` for every sub-issue it completes, one per line.
- Do not close a parent in the pull request. A parent is closed when all its sub-issues are closed **and** its "done when" line has been checked and is true.
- When a parent closes, tick its box in `FEATURES.md`.
- If the work changes the design, update `SPEC.md` in the same pull request.
- If the work adds or changes a component or feature, update the docs site in the same pull request. See [Docs site](#docs-site).
- If new sub-work turns up, create a sub-issue under the right parent with the `task` label and the slice's milestone, rather than doing it unrecorded.

## Planning later slices

Slices 3 onwards have parent issues but no sub-issues. Break a slice into
sub-issues when it becomes the next one, not earlier.

## Build and test

### Orchestrator

The orchestrator is a Python package in `orchestrator/`, managed with `uv`;
[orchestrator/README.md](orchestrator/README.md) has the detail.

```bash
cd orchestrator
uv run jarvis-orchestrator      # run it on port 8700; needs Ollama
uv run jarvis ask "what time is it?"   # ask the running orchestrator from a terminal
uv run pytest                   # unit and integration tests; needs nothing else
uv run pytest -m live           # the same service against the real LLM; needs Ollama
uv run python -m evals.run --model qwen3:8b   # sixty real requests against a model; needs Ollama
uv run ruff check . && uv run ruff format --check .
```

- Every change to the orchestrator comes with unit tests in `tests/unit` and,
  where it changes what the service does over HTTP, an integration test in
  `tests/integration`.
- `uv run pytest` and the two `ruff` commands must pass before a pull request;
  the `Tests` workflow runs the same on every pull request.
- Run `uv run pytest -m live` before a pull request that changes the prompt,
  the LLM client or the turn loop. A real model's wording varies, so live tests
  check what must be true of any good answer, never exact text; run a new one
  ten times before trusting it.
- Nothing in the orchestrator may depend on Ollama: only the OpenAI-compatible
  API.
- Tool servers are listed in `orchestrator/tools.toml`, which is not in git;
  `tools.toml.example` is. `tests/fake_tool_server.py` is a real MCP server
  for tests and for trying tool calling by hand.
- A change to the prompt is measured, not guessed: run the affected live test
  many times before and after.
- The model is chosen from `orchestrator/evals`: run it against a candidate
  before changing `LLM_MODEL`, and commit the result file it writes.

### Home Assistant agent

The Jarvis agent is a Home Assistant integration in
`homeassistant/custom_components/jarvis`, with its own `uv` project;
[homeassistant/README.md](homeassistant/README.md) has the detail.

```bash
cd homeassistant
uv run pytest                   # inside a real Home Assistant core; needs Python 3.14, which uv fetches
uv run ruff check . && uv run ruff format --check .
```

- Every change to the agent comes with a test in `homeassistant/tests`. Both
  commands must pass before a pull request; the `Tests` workflow runs them.
- The tests run against the Home Assistant release the test harness is pinned
  to. `deploy/test-stack.sh` is what runs the agent in the image actually
  used, so run it after any change to the agent too.
- The agent stays thin: it carries words and the room to the orchestrator and
  back. Behaviour belongs in the orchestrator.

### Platform

The platform is in `deploy/`; [deploy/README.md](deploy/README.md) has the
detail.

```bash
cd deploy
./setup.sh                      # bring everything up and configure Home Assistant; safe to re-run
SKIP_CONFIGURE=1 ./setup.sh     # services and network checks only, no account needed
docker compose ps               # what is running
./move-state.sh export          # pack Home Assistant's state into one archive
./test-stack.sh                 # end-to-end test of the three scripts on a throwaway stack
```

- `setup.sh` asks for the Home Assistant account at a terminal. Without a
  terminal it needs `HA_USERNAME` and `HA_PASSWORD`, or `SKIP_CONFIGURE=1`;
  otherwise it fails.
- Run `./test-stack.sh` after any change to `setup.sh`, `configure-ha.py`,
  `move-state.sh`, `compose.yaml` or the Home Assistant agent. It also starts
  a real orchestrator on its own port, so it needs `uv`. It runs a second stack as the Compose
  project `jarvis-test` on its own ports and removes it afterwards. It needs
  Docker and Ollama running and takes a few minutes.
- Never run `docker compose down -v` in `deploy/` to clean up after a test:
  there it acts on the real stack and deletes its volumes.
- `configure-ha.py` uses the calls Home Assistant's own pages make. Run the
  test after changing `HA_IMAGE`.

## Docs site

The site at https://magna-nz.github.io/jarvis/ must always describe the system
as it is. Anything new, and any feature, updates it in the same pull request as
the code, never afterwards:

- A new component or feature gets its own section or is added to the section it belongs in, and appears in the diagrams it affects.
- A change to how something works updates the prose, the diagram and any example in the code rail that shows it.
- When something moves from designed to built, say so on the site, and update the roadmap table.
- If a pull request needs no site change, say why in its description.

`docs/` is served by GitHub Pages from `main`. It is hand-written HTML with no
build step. Diagrams are standalone SVG files with a light card background so
they read in both themes; sequence diagrams are Mermaid, inline.
