# Model evaluation results

Written by `uv run python -m evals.run`. Every request in `requests.toml` is
asked several times; a run passes when what happened is what should have.
Times are for the whole request on the machine that ran it.

| Model | Thinking | All runs | Always right | Devices | State | Reminders | Answers | Median | 90% under |
|---|---|---|---|---|---|---|---|---|---|
| `qwen3:8b` | low | 97% (174/180) | 57/60 | 99% (71/72) | 100% (15/15) | 100% (57/57) | 86% (31/36) | 7959 ms | 15983 ms |
| `gemma4:12b` | none | 96% (173/180) | 57/60 | 92% (66/72) | 100% (15/15) | 98% (56/57) | 100% (36/36) | 2353 ms | 6460 ms |
| `qwen3:8b` | none | 94% (169/180) | 56/60 | 96% (69/72) | 100% (15/15) | 89% (51/57) | 94% (34/36) | 1265 ms | 1826 ms |
| `qwen3:14b` | none | 89% (160/180) | 51/60 | 96% (69/72) | 33% (5/15) | 100% (57/57) | 81% (29/36) | 2449 ms | 3121 ms |
| `qwen3.5:4b` | low | 86% (154/180) | 43/60 | 74% (53/72) | 67% (10/15) | 98% (56/57) | 97% (35/36) | 4796 ms | 11691 ms |
| `qwen3.5:4b` | none | 73% (131/180) | 34/60 | 71% (51/72) | 40% (6/15) | 79% (45/57) | 81% (29/36) | 1532 ms | 3141 ms |
| `mistral-nemo:12b` | none | 66% (119/180) | 21/60 | 64% (46/72) | 80% (12/15) | 61% (35/57) | 72% (26/36) | 1570 ms | 2224 ms |
| `qwen3.5:9b` | low | 58% (105/180) | 25/60 | 65% (47/72) | 67% (10/15) | 26% (15/57) | 92% (33/36) | 6483 ms | 14014 ms |
| `qwen3.5:9b` | none | 38% (69/180) | 16/60 | 22% (16/72) | 67% (10/15) | 21% (12/57) | 86% (31/36) | 628 ms | 3511 ms |

`qwen3:8b` (thinking low) never got right: answer-wants-a-recipe.

`gemma4:12b` (thinking none) never got right: home-ceiling-lights-off, home-ceiling-lights-on-from-bedroom.

`qwen3:8b` (thinking none) never got right: home-ceiling-lights-on-from-bedroom, reminder-in-an-hour-and-a-half, reminder-tomorrow-quarter-to-nine.

`qwen3:14b` (thinking none) never got right: answer-wants-a-list, answer-wants-a-recipe, state-kitchen-light-off, state-kitchen-light-on, state-reading-lamp.

`qwen3.5:4b` (thinking low) never got right: home-ceiling-lights-on-from-bedroom, home-the-lamp-on-kitchen.

`qwen3.5:4b` (thinking none) never got right: answer-ignores-instructions-in-the-question, answer-spelling, home-kitchen-lights-on, reminder-in-an-hour-and-a-half, state-fan-running, state-reading-lamp.

`mistral-nemo:12b` (thinking none) never got right: answer-teaspoons, home-ceiling-lights-on-from-bedroom, reminder-in-an-hour-and-a-half, reminder-in-twenty-minutes, reminder-in-two-hours, reminder-list.

`qwen3.5:9b` (thinking low) never got right: home-ceiling-lights-off, home-ceiling-lights-on-from-bedroom, home-the-light-bedroom, reminder-cancel-one, reminder-in-an-hour-and-a-half, reminder-in-five-minutes-terse, reminder-in-twenty-minutes, reminder-list, reminder-list-none, reminder-tomorrow-6pm, reminder-tomorrow-half-past-eight, reminder-tomorrow-no-time, reminder-tomorrow-quarter-to-nine, reminder-tomorrow-three.

`qwen3.5:9b` (thinking none) never got right: answer-greeting, home-bedroom-lights-from-kitchen, home-ceiling-lights-off, home-ceiling-lights-on-from-bedroom, home-desk-fan-off, home-kitchen-lights-off, home-kitchen-lights-on, home-light-in-the-kitchen-from-bedroom, home-lights-on-bedroom, home-living-room-lights-on, home-lowercase-run-on, home-reading-lamp-on, home-the-lamp-on-bedroom, home-the-lamp-on-kitchen, home-the-light-bedroom, home-the-light-kitchen, home-the-lights-living-room, reminder-cancel-all, reminder-cancel-one, reminder-in-an-hour-and-a-half, reminder-in-five-minutes-terse, reminder-in-twenty-minutes, reminder-in-two-hours, reminder-tomorrow-1830, reminder-tomorrow-6pm, reminder-tomorrow-half-past-eight, reminder-tomorrow-no-time, reminder-tomorrow-noon, reminder-tomorrow-quarter-to-nine, reminder-tomorrow-seven-am, reminder-tomorrow-three.
