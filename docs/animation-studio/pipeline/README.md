# Character explainer pipeline

A design, not yet a product. It defines how one topic becomes a 2D cartoon in which original
characters act out how something works. Only the last command (`video-studio publish`) exists today.

| File | What it is |
| --- | --- |
| `character_explainer.pipeline.json` | The chain: 19 stages, each with its command, inputs, outputs, gate, retries and idempotency key. Also the format numbers, the design decisions and the open risks. |
| `pipeline.schema.json` | The shape every pipeline definition must have. |
| `contracts.schema.json` | The JSON files stages pass to each other (cast, script, rig, voice, timing, QA report, approval, ...). |
| `../episode.schema.json` | The episode itself. Shared with the research kit; not redefined here. |
| `tests/test_animation_pipeline_contract.py` | Proves the chain is whole. |

## How the chain reads

```mermaid
flowchart LR
  brief --> research --> cast --> script --> shotplan
  cast --> rig_build
  cast --> background_build
  script --> voice
  shotplan --> timing
  voice --> timing --> bind --> validate
  rig_build --> bind
  background_build --> bind
  voice --> bind
  validate --> animatic --> render_shots --> assemble
  voice --> mix
  bind --> mix --> assemble --> qa --> approve --> package --> publish
```

Each stage input says where it comes from: `param:<name>` is a run setting, `stage:<id>.<output>` is a
file an earlier stage wrote. A runner needs nothing else to order the work.

- **Models write plans, code writes numbers.** `brief`, `research`, `cast`, `script`, `shotplan`,
  `rig_build` and `package` call a model and must return JSON that passes a schema. `timing`, `bind`, `validate`,
  `render_shots`, `mix`, `assemble` and `qa` are plain code: the same input gives the same bytes.
- **Three gates always need a person:** new character art (`rig_build`), the finished video (`approve`)
  and `publish`. The others are `skippable`: a show with an approved cast and approved locations runs them as
  automatic, so the user types one topic and answers two questions: approve the video, then publish it.
- **Idempotency key.** The listed values are hashed to name a stage's result. Same key, same stored
  output, nothing spent. Changing one line of dialogue re-speaks one line and re-renders the shots that
  use it.

## What is not solved

Read `open_risks` in the pipeline file before starting work. The first thing to build is the `rig_build`
spike: nothing in this repository makes layered character art today, and the rest of the chain is only
worth building if that result is good enough to publish.

## Where the format numbers come from

`format` holds measurements of one public video in this style (length, frame rate, shot count, word
count, number of speaking roles). Nothing else from that video is stored or reused: no frames, no script,
no characters, no audio. See `docs/MEDIA_RIGHTS.md`.

## Check it

```bash
uv run pytest -q tests/test_animation_pipeline_contract.py
```
