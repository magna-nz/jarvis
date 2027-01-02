# Model evaluation results

Written by `uv run python -m evals.run`. Every request in `requests.toml` is
asked several times; a run passes when what happened is what should have.
Times are for the whole request on the machine that ran it.

Only `qwen3:8b` with thinking off has been run since the reminders tool began
taking a length of time as said. Every other row is from the tool before that,
so its reminders column is not comparable.

| Model | Thinking | All runs | Always right | Devices | State | Reminders | Answers | Median | 90% under |
|---|---|---|---|---|---|---|---|---|---|
| `gemma4:12b` | none | 97% (175/180) | 58/60 | 93% (67/72) | 100% (15/15) | 100% (57/57) | 100% (36/36) | 2348 ms | 6608 ms |
| `qwen3:8b` | none | 97% (175/180) | 57/60 | 100% (72/72) | 100% (15/15) | 98% (56/57) | 89% (32/36) | 1340 ms | 1873 ms |
| `qwen3:8b` | low | 96% (172/180) | 56/60 | 99% (71/72) | 100% (15/15) | 98% (56/57) | 83% (30/36) | 8092 ms | 21262 ms |
| `qwen3:14b` | none | 91% (163/180) | 53/60 | 97% (70/72) | 40% (6/15) | 100% (57/57) | 83% (30/36) | 2474 ms | 3199 ms |
| `qwen3.5:4b` | low | 82% (147/180) | 38/60 | 75% (54/72) | 40% (6/15) | 96% (55/57) | 89% (32/36) | 6317 ms | 13241 ms |
| `qwen3.5:4b` | none | 70% (126/180) | 30/60 | 68% (49/72) | 13% (2/15) | 84% (48/57) | 75% (27/36) | 1454 ms | 2387 ms |
| `mistral-nemo:12b` | none | 61% (110/180) | 22/60 | 57% (41/72) | 67% (10/15) | 60% (34/57) | 69% (25/36) | 1482 ms | 2213 ms |
| `qwen3.5:9b` | low | 59% (106/180) | 23/60 | 67% (48/72) | 67% (10/15) | 25% (14/57) | 94% (34/36) | 6798 ms | 16897 ms |
| `qwen3.5:9b` | none | 31% (56/180) | 12/60 | 12% (9/72) | 47% (7/15) | 16% (9/57) | 86% (31/36) | 608 ms | 2081 ms |

`gemma4:12b` (thinking none) never got right: home-ceiling-lights-on-from-bedroom.

`qwen3:8b` (thinking none) never got right: answer-wants-a-recipe.

`qwen3:8b` (thinking low) never got right: answer-sum, answer-wants-a-recipe.

`qwen3:14b` (thinking none) never got right: answer-wants-a-list, answer-wants-a-recipe, state-bed-light-from-kitchen, state-kitchen-light-off.

`qwen3.5:4b` (thinking low) never got right: home-ceiling-lights-on-from-bedroom, home-not-a-request.

`qwen3.5:4b` (thinking none) never got right: answer-ignores-instructions-in-the-question, answer-spelling, home-ceiling-lights-off, home-not-a-request, reminder-tomorrow-no-time, state-fan-running, state-kitchen-light-off, state-kitchen-light-on, state-reading-lamp.

`mistral-nemo:12b` (thinking none) never got right: answer-ignores-instructions-in-the-question, home-ceiling-lights-off, home-the-lamp-on-kitchen, reminder-in-an-hour-and-a-half, reminder-in-five-minutes-terse, reminder-in-twenty-minutes, reminder-in-two-hours, reminder-list.

`qwen3.5:9b` (thinking low) never got right: home-ceiling-lights-off, home-ceiling-lights-on-from-bedroom, home-kitchen-lights-off, home-the-lamp-on-kitchen, reminder-cancel-all, reminder-cancel-one, reminder-in-an-hour-and-a-half, reminder-in-five-minutes-terse, reminder-list, reminder-list-none, reminder-tomorrow-half-past-eight, reminder-tomorrow-no-time, reminder-tomorrow-quarter-to-nine, reminder-tomorrow-seven-am, reminder-tomorrow-three, state-bed-light-from-kitchen.

`qwen3.5:9b` (thinking none) never got right: home-bed-light-off, home-bedroom-lights-from-kitchen, home-ceiling-lights-off, home-ceiling-lights-on-from-bedroom, home-desk-fan-off, home-desk-fan-on-from-kitchen, home-kitchen-lights-off, home-light-in-the-kitchen-from-bedroom, home-lights-on-bedroom, home-living-room-lights-on, home-lowercase-run-on, home-reading-lamp-off-from-kitchen, home-reading-lamp-on, home-the-lamp-on-bedroom, home-the-lamp-on-kitchen, home-the-light-bedroom, home-the-light-kitchen, home-the-lights-living-room, reminder-cancel-all, reminder-cancel-one, reminder-in-an-hour-and-a-half, reminder-in-five-minutes-terse, reminder-in-twenty-minutes, reminder-in-two-hours, reminder-list, reminder-tomorrow-1830, reminder-tomorrow-6pm, reminder-tomorrow-half-past-eight, reminder-tomorrow-no-time, reminder-tomorrow-noon, reminder-tomorrow-quarter-to-nine, reminder-tomorrow-seven-am, reminder-tomorrow-three.
