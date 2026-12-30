# facelessig

CLI for generating Instagram-ready quote/motivational images across multiple AI-generated visual styles. Built for spinning up faceless IG pages and monetizing them via products, services, and ads.

## What it does

1. Generate a niche-specific quote bank (or paste your own).
2. Pick a **style pack** (anime, cinematic, renaissance, minimalist, retro, dark, neon, nature, …).
3. Pick a **text template** (headline-top, centered, bottom-subtitle, …).
4. Batch-generate images at IG-native aspect ratios (4:5, 1:1, 9:16).
5. Get a folder of PNGs + a `manifest.json` with prompts, quotes and dry-run seeds. OpenAI images are not reproducible by seed.

## Quick start

```bash
# install
pip install -e .

# configure
cp .env.example .env
# edit .env → OPENAI_API_KEY (https://platform.openai.com/api-keys), ANTHROPIC_API_KEY

# usage
faceless styles list
faceless quotes --niche stoicism --count 30
faceless gen --style anime --template headline_top --quotes quotes.json --count 30
faceless gen --style cinematic --quote "Discipline is freedom." --count 1
```

## Output

```
output/
  20260501-stoicism-anime/
    post_001.png
    post_002.png
    ...
    manifest.json
```

## Roadmap

- v1: CLI, 8 style packs, 5 text templates, batch generation
- v2: Web UI (Next.js), gallery, A/B testing, niche presets
- v3: IG scheduler integration, analytics, multi-account management

## License

MIT

## Output safety

Each invocation atomically reserves its own unique output directory. A concurrent run never overwrites images or manifests from a prior invocation. Existing output files are opened in exclusive-create mode. Manifest seeds are deterministic **only for local dry-run backgrounds**; OpenAI does not accept or replay these seeds. Do not treat an OpenAI image manifest as byte-reproducible.
