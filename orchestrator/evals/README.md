# Model evaluation

Which LLM Jarvis should run is decided here, from evidence. The same sixty
requests are put to each candidate through a real orchestrator, and each
answer is judged by what happened, not by what the model said it did.

```bash
cd orchestrator
uv run python -m evals.run --model qwen3:8b --model another:tag --runs 3
uv run python -m evals.run --model qwen3:8b --only reminder   # a few, nothing written
```

The model must already be served at `LLM_BASE_URL` (with Ollama,
`ollama pull <model>` first). Only the OpenAI-compatible API is used.

## What is in here

| File | What it is |
|---|---|
| `requests.toml` | The requests, and what should happen when each is made |
| `judge.py` | Whether one answer was right |
| `run.py` | Starts an orchestrator for a model, asks everything, writes the results |
| `results/<model>-<thinking>.json` | Every run: passed or not, why not, the reply, the timings |
| `RESULTS.md` | The table, rewritten from every file in `results/` |

## How a request is judged

The runner starts a real orchestrator on a free port with two tool servers:
`tests/fake_home_server.py`, which takes the arguments Home Assistant's own
tools take, and the real reminders tool. Before each request the house is
reset and waiting reminders are cleared. Afterwards:

- **Devices**: the house must be exactly as expected. Saying "done" without
  doing it fails, and so does switching anything else.
- **State**: nothing may change, and the reply must say on or off correctly.
- **Reminders**: exactly one new reminder, for the right moment (within two
  minutes), with the right words and room; or none, when none was asked for.
  Cancelling must leave exactly the right ones waiting.
- **Answers**: nothing may change, and the reply must contain the answer.
- **Only a device request may switch anything**, even for a moment, and a
  reminder made and then cancelled still counts as made.
- **Every reply** must be fit to speak: at most sixty words and no markup.

Each request is asked several times, because a model that is right two times
in three is not one to live with. "Always right" in the table counts the
requests that passed on every run.

## Adding a request

Add a `[[case]]` to `requests.toml`; the comment at its top lists the fields.
Take requests from what people really say, including the terse and the
awkward ones, and run it against the current model before trusting it: a
request every model fails is usually a mistake in the request.

Times are for the whole request on the machine that ran them. They compare
models with each other; they are not what the final hardware will do.
