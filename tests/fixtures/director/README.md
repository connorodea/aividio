# Director fixtures

LLM replies recorded from live runs with `scripts/director_samples.py --record` (one JSON object per call:
`{"step", "reply"}`), replayed offline by `ReplayChat`. `octopus/` holds the planning and writing stages of
"Why octopuses are so intelligent" (cinematic, 90 s cap), recorded 2026-10-25 with anthropic/claude-sonnet-5
(writer, judge) and anthropic/claude-haiku-5.5 (brief).

The `critic:after-verify` reply (the critic re-judging the fact-checked script, added after recording) reuses the
recorded `critic` reply.
