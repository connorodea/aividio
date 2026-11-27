# Channels

Each subdirectory is one faceless YouTube channel. Each channel is one `config.yml` + its assets.

## Add a new channel

```
channels/<slug>/
  config.yml              # required
  assets/                 # logo, intro card, custom fonts
  state/                  # generated; tracks used topics + publish history
```

Then run the pipeline:

```
./pipeline.py channels/<slug>/config.yml --topic "..."
```

## Why this layout

Scaling horizontally = one process iterates `channels/*/config.yml`. Adding a
channel = adding a directory. No code changes.

## Channel config shape

See `jung-wisdom/config.yml` for the reference. Required top-level keys:

- `channel.slug` — must match dir name
- `format_spec_ref` — path to a `specs/<id>.json` produced by `format_spec.py`
- `content`, `narration`, `visuals`, `branding`, `publishing`, `guardrails`
