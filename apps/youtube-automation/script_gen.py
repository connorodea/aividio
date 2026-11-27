#!/usr/bin/env python3
"""
script_gen — generate a long-form narration script for a faceless channel.
Text providers: OpenAI gpt-5.5 (default), Anthropic Claude (Opus 4.7,
prompt-cached; ``claude`` or ``anthropic``), OpenRouter, and Fireworks AI
serverless (DeepSeek V4.1 Flash by default). Set SCRIPT_PROVIDER or --provider.

Inputs:
  • channels/<slug>/config.yml  (channel bible)
  • specs/<id>.json             (format spec extracted by format_spec.py)
  • --topic "..."               (specific topic; otherwise auto-pick from themes)

Output:
  • scripts/<slug>/<YYYYMMDD>_<slug>_<topic>.md
  • A companion .json with chapter beats + B-roll cue suggestions per beat.

Usage:
    ./script_gen.py channels/jung-wisdom/config.yml --topic "the shadow"
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import random
import re
import sys
from pathlib import Path

import yaml
from env_utils import load_dotenv_safe

# --- Provider configuration --------------------------------------------------
CLAUDE_MODEL = "claude-opus-4-7"               # Anthropic Opus 4.7 (1M context)
DEFAULT_OPENAI_MODEL = os.environ.get("OPENAI_MODEL", "gpt-5.5")
DEFAULT_ANTHROPIC_MODEL = CLAUDE_MODEL
OPENROUTER_MODEL = "deepseek/deepseek-chat"     # cheap OpenRouter fallback (override via SCRIPT_MODEL)
FIREWORKS_DEFAULT_MODEL = "accounts/fireworks/models/deepseek-v4p1-flash"  # DeepSeek V4.1 Flash serverless
FIREWORKS_MODEL_ENV = "FIREWORKS_MODEL"         # optional env override for the default
DEFAULT_PROVIDER = "openai"
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
FIREWORKS_BASE_URL = "https://api.fireworks.ai/inference/v1"
TYPESAFE_URL = "https://api.typesafe.ai/v1/systemone"

SYSTEM_PROMPT = """You are a senior YouTube scriptwriter for faceless long-form channels.
You write essayistic, voiceover-only narration — no presenter, no on-screen text directions
inside the spoken text. Output is the spoken script the TTS engine will read, plus structured
metadata for the assembly pipeline.

Hard rules:
- Write to the WPM, duration, and tone targets in the format spec exactly.
- Never use the words "subscribe", "like the video", or "comment below" inside the body
  (those go only in the explicit `cta` section at the end).
- Never name living public figures except the philosopher/author the channel is built on.
- No claims about medical, legal, or financial outcomes.
- Output ONLY valid JSON matching the schema in the user prompt. No prose outside the JSON.
"""


def load_env() -> None:
    load_dotenv_safe(Path(__file__).parent / ".env")


def _anthropic_key() -> str:
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        raise SystemExit("ANTHROPIC_API_KEY not set (put it in .env or your shell).")
    return key


def load_channel(path: Path) -> dict:
    return yaml.safe_load(path.read_text())


def load_spec(path: Path) -> dict:
    return json.loads(path.read_text())


def slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:60] or "untitled"


def build_user_prompt(channel: dict, spec: dict, topic: str,
                      signals: dict | None = None,
                      cohort: dict | None = None) -> str:
    brief = spec.get("derived_style_brief", {})
    hook_example = spec.get("hook", {}).get("text", "")[:600]
    close_example = spec.get("cta_or_close", {}).get("text", "")[:400]

    target_min = channel["content"]["target_duration_min"]
    target_words = int(channel["narration"]["wpm_target"] * target_min)

    # Mined viewer comments, if any. Rendered by audience_signals so the
    # untrusted-data fencing lives next to the sanitiser, not here. Placed ahead
    # of the "# Important" split so it lands inside the cached prefix and costs
    # nothing per run.
    # Measured niche norms across many videos, if a cohort spec was built. Only
    # parameters the cohort actually holds tightly are stated as targets — see
    # cohort_spec.prompt_block.
    cohort_block = ""
    if cohort:
        import cohort_spec  # lazy: the default path has no cohort to load
        rendered_cohort = cohort_spec.prompt_block(cohort)
        if rendered_cohort:
            cohort_block = rendered_cohort + "\n"

    audience_block = ""
    if signals:
        import audience_signals  # lazy: the default path has no signals to load
        rendered = audience_signals.prompt_block(signals)
        if rendered:
            audience_block = rendered + "\n"

    schema = {
        "title": "string — clickable but honest. <= 80 chars.",
        "thumbnail_concept": "string — short visual prompt for a thumbnail generator.",
        "description": "string — 250-450 chars. Hook + 2-line summary. No emojis.",
        "tags": ["string", "..."],
        "duration_target_min": target_min,
        "word_count_target": target_words,
        "chapters": [
            {
                "index": "int (0-based)",
                "title": "string",
                "approx_start_s": "int",
                "approx_words": "int",
                "broll_cues": ["short visual prompt 1", "short visual prompt 2"],
                "narration": "string — the actual spoken paragraph(s) for this chapter, prose only.",
            }
        ],
        "cta": {
            "narration": "string — gentle, 1-2 sentences, channel-appropriate.",
            "broll_cues": ["string"],
        },
    }

    return f"""# Task
Write the next script for the YouTube channel below. Topic: "{topic}".

# Channel bible (YAML)
```yaml
{yaml.safe_dump(channel, sort_keys=False)}
```

# Format spec derived from a top-performing reference video
- duration target: ~{target_min} minutes (~{target_words} words at {channel['narration']['wpm_target']} wpm)
- narration pace: {brief.get('narration_pace')}
- tone: {brief.get('tone_hint')}
- visual style: {brief.get('visual_style')} (~{brief.get('avg_scene_length_target_s')}s avg scene)
- structure: {brief.get('structure_hint')}
- palette (hex, for thumbnail/B-roll vibe): {brief.get('palette_hex')}

{cohort_block}{audience_block}# Hook from the reference (style, not content — never copy):
{hook_example}

# Close from the reference (style, not content — never copy):
{close_example}

# Output schema (JSON only — match exactly)
```json
{json.dumps(schema, indent=2)}
```

# Important
- The narration in `chapters[*].narration` is what the TTS will literally speak.
  Write in flowing prose. No stage directions, no headings inside narration, no markdown.
- 6-10 chapters. Each chapter 400-900 words.
- Total narration word count must land within +/- 10% of word_count_target.
- B-roll cues are short search-engine-style queries (e.g. "lone figure misty forest dawn").
- Do not mention the channel name, reference video, or any URLs inside narration.
- Output ONLY the JSON object. No fences, no commentary.
"""


def _parse_script_json(text: str) -> dict:
    """Strip code fences and parse the model's JSON; fail loudly with a raw dump."""
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.MULTILINE).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        Path("scripts/_last_raw.txt").write_text(text)
        raise SystemExit(f"Model returned invalid JSON: {e}. Raw saved to scripts/_last_raw.txt") from None


def _generate_claude(channel: dict, spec: dict, topic: str, model: str,
                     signals: dict | None = None,
                     cohort: dict | None = None) -> dict:
    from anthropic import Anthropic  # lazy: only the Claude path needs it

    load_env()
    client = Anthropic(api_key=_anthropic_key())
    user_prompt = build_user_prompt(channel, spec, topic, signals, cohort)

    # Prompt caching: pin the channel bible + format spec as a cached block.
    # The topic line is the only thing that changes between calls for the same channel.
    cache_payload = user_prompt.rsplit("# Important", 1)[0]
    tail = "# Important" + user_prompt.rsplit("# Important", 1)[1]

    resp = client.messages.create(
        model=model,
        max_tokens=16000,
        system=[
            {
                "type": "text",
                "text": SYSTEM_PROMPT,
                "cache_control": {"type": "ephemeral"},
            }
        ],
        messages=[
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": cache_payload,
                        "cache_control": {"type": "ephemeral"},
                    },
                    {"type": "text", "text": tail},
                ],
            }
        ],
    )

    text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text").strip()
    return _parse_script_json(text)


def extract_json(text: str) -> dict:
    """Tolerant JSON extraction: strips fences, skips prose before the first ``{``."""
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.MULTILINE).strip()
    if not text.startswith("{"):
        start = text.find("{")
        if start >= 0:
            text = text[start:]
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        end = text.rfind("}")
        if end >= 0:
            return json.loads(text[: end + 1])
        raise


def _generate_openai(channel: dict, spec: dict, topic: str, model: str,
                     signals: dict | None = None, cohort: dict | None = None) -> dict:
    from openai import OpenAI

    load_env()
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        raise SystemExit("OPENAI_API_KEY not set (in .env or shell).")
    client = OpenAI(api_key=api_key)
    user_prompt = build_user_prompt(channel, spec, topic, signals, cohort)
    # System + channel bible first, topic last, so OpenAI's automatic prefix cache applies.
    resp = client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
        response_format={"type": "json_object"},
        max_completion_tokens=16000,
    )
    return extract_json(resp.choices[0].message.content or "")


def _narration_word_count(script: dict) -> int:
    """Total spoken words in a generated script (chapters + CTA)."""
    total = 0
    for ch in script.get("chapters", []):
        total += len(str(ch.get("narration", "")).split())
    total += len(str(script.get("cta", {}).get("narration", "")).split())
    return total


def _word_target(channel: dict) -> int:
    """Minimum narration word count derived from the channel config."""
    return int(channel["narration"]["wpm_target"] * channel["content"]["target_duration_min"])


def _expand_prompt(script: dict, target: int) -> str:
    """Follow-up instruction to lengthen an under-length draft to the target."""
    current = _narration_word_count(script)
    return f"""Your previous draft for this video has {current} words of
narration, but the target is {target} words (+/- 10%). Return the COMPLETE
JSON again (same schema, same keys) with each chapter's "narration" deepened
and lengthened so the total lands within +/- 10% of {target}. Keep 6-10
chapters; lengthen by developing the ideas further, not padding. Keep the
title, tags, description, and broll_cues unless a change genuinely helps:

```json
{json.dumps(script, ensure_ascii=False)}
```"""


def _generate_openai_compat(
    channel: dict, spec: dict, topic: str, model: str,
    *, base_url: str, api_key_name: str, extra_headers: dict | None = None,
    signals: dict | None = None, cohort: dict | None = None,
) -> dict:
    """Generate via any OpenAI-compatible chat completions endpoint.

    Cheap/fast models (e.g. DeepSeek V4.1 Flash) often under-shoot long-form
    word targets, so the draft is expanded in follow-up passes until it lands
    within 90% of the channel's target word count (max 2 extra passes).
    """
    load_dotenv_safe(Path(__file__).parent / ".env")
    api_key = os.environ.get(api_key_name)
    if not api_key:
        raise SystemExit(f"{api_key_name} not set (needed for this provider)")
    from openai import OpenAI

    client = OpenAI(base_url=base_url, api_key=api_key)
    user_prompt = build_user_prompt(channel, spec, topic, signals, cohort)
    request_kwargs: dict = {}
    if extra_headers:
        request_kwargs["extra_headers"] = extra_headers
    messages: list[dict] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_prompt},
    ]
    resp = client.chat.completions.create(
        model=model,
        messages=messages,
        response_format={"type": "json_object"},
        max_tokens=16000,
        **request_kwargs,
    )
    script = _parse_script_json((resp.choices[0].message.content or "").strip())

    target = _word_target(channel)
    for _ in range(2):
        if _narration_word_count(script) >= 0.9 * target:
            break
        resp = client.chat.completions.create(
            model=model,
            messages=[
                *messages,
                {"role": "assistant", "content": json.dumps(script, ensure_ascii=False)},
                {"role": "user", "content": _expand_prompt(script, target)},
            ],
            response_format={"type": "json_object"},
            max_tokens=16000,
            **request_kwargs,
        )
        script = _parse_script_json((resp.choices[0].message.content or "").strip())
    return script


def _generate_openrouter(channel: dict, spec: dict, topic: str, model: str,
                         signals: dict | None = None,
                         cohort: dict | None = None) -> dict:
    """Generate via OpenRouter's OpenAI-compatible endpoint (no-Claude fallback)."""
    return _generate_openai_compat(
        channel, spec, topic, model,
        base_url=OPENROUTER_BASE_URL,
        api_key_name="OPENROUTER_API_KEY",
        extra_headers={
            "HTTP-Referer": "https://github.com/connorodea/YoutubeAutomation",
            "X-Title": "FilmFusion",
        },
        signals=signals, cohort=cohort,
    )


def _generate_fireworks(channel: dict, spec: dict, topic: str, model: str,
                        signals: dict | None = None,
                        cohort: dict | None = None) -> dict:
    """Generate via Fireworks AI serverless (OpenAI-compatible; DeepSeek V4.1 Flash default)."""
    return _generate_openai_compat(
        channel, spec, topic, model,
        base_url=FIREWORKS_BASE_URL,
        api_key_name="FIREWORKS_API_KEY",
        signals=signals, cohort=cohort,
    )


def generate(channel: dict, spec: dict, topic: str,
             signals: dict | None = None, cohort: dict | None = None,
             provider: str = DEFAULT_PROVIDER, model: str | None = None) -> dict:
    """Generate a script with the selected text provider.

    ``provider`` is ``openai`` (default), ``claude``/``anthropic`` (Anthropic), ``openrouter`` (any
    OpenAI-compatible model via OpenRouter), or ``fireworks`` (Fireworks AI
    serverless — DeepSeek V4.1 Flash by default). ``model`` defaults per-provider.
    """
    if provider == "openrouter":
        return _generate_openrouter(channel, spec, topic, model or OPENROUTER_MODEL,
                                    signals, cohort)
    if provider == "fireworks":
        default = os.environ.get(FIREWORKS_MODEL_ENV, FIREWORKS_DEFAULT_MODEL)
        return _generate_fireworks(channel, spec, topic, model or default,
                                   signals, cohort)
    if provider == "openai":
        return _generate_openai(channel, spec, topic, model or DEFAULT_OPENAI_MODEL,
                                signals, cohort)
    if provider in ("claude", "anthropic"):
        return _generate_claude(channel, spec, topic, model or CLAUDE_MODEL,
                                signals, cohort)
    raise SystemExit(f"Unknown provider {provider!r}; expected 'openai', 'claude'/'anthropic', 'openrouter', or 'fireworks'")


# Public names used by tests/other callers.
generate_openai = _generate_openai
generate_anthropic = _generate_claude


def choose_topic_via_jev(channel: dict) -> str:
    """Pick the strongest topic theme with Jev's Choice primitive (TypeSafe System One).

    Jev is a decision model, not a text generator, so this is the honest Jev
    placement in the script stage: it *chooses* the topic angle from the
    channel's theme pool; the narration prose is still written by a text LLM.
    """
    import urllib.request

    api_key = os.environ.get("TYPESAFE_API_KEY")
    if not api_key:
        raise SystemExit("TYPESAFE_API_KEY not set (Jev topic selection needs it)")
    themes = channel.get("content", {}).get("topic_themes", []) or ["self"]

    body = json.dumps({
        "model": os.environ.get("TYPESAFE_MODEL", "jev-latest"),
        "state": {
            "channel": channel["channel"]["name"],
            "niche": channel.get("channel", {}).get("niche", ""),
            "themes": themes,
        },
        "questions": {
            "best_topic": {
                "type": "choice",
                "criteria": {t: t for t in themes},
                "instructions": {
                    "goal": f"Pick the strongest next video topic for the {channel['channel']['name']} channel.",
                    "rules": "One topic only. Prefer the theme most distinct from the others.",
                },
            }
        },
    })
    req = urllib.request.Request(
        TYPESAFE_URL, method="POST", data=body.encode(),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        answer = json.load(r)["answers"]["best_topic"]
    choice = answer.get("choice")
    if choice not in themes:
        raise SystemExit(f"Jev returned an invalid topic choice: {choice!r}")
    return choice


def select_topic(channel: dict, use_niche_research: bool = False, *,
                 validate: bool = False, use_competitors: bool = False
                 ) -> tuple[str, bool]:
    """Return ``(topic, from_niche_research)`` for *channel*.

    ``from_niche_research`` is ``True`` ONLY when the niche researcher actually
    supplied the topic — i.e. *use_niche_research* is set AND
    :func:`niche_research.pick_best_topic` returned a non-empty string. It is
    ``False`` for the ``random.choice`` fallback (flag off, or niche research
    returned ``None``/empty), so callers can record only genuine niche picks.
    """
    themes = channel.get("content", {}).get("topic_themes", []) or ["self"]
    if use_niche_research:
        import niche_research  # lazy: default path never touches the network
        best = niche_research.pick_best_topic(channel, validate=validate,
                                              use_competitors=use_competitors)
        if best:
            return best, True
    return random.choice(themes), False


def pick_topic(channel: dict, use_niche_research: bool = False) -> str:
    """Return a topic to write about for *channel* (drops the source flag).

    Thin wrapper over :func:`select_topic` that preserves the historical
    signature/behavior — niche pick when available, ``random.choice(themes)``
    otherwise.
    """
    return select_topic(channel, use_niche_research)[0]


def write_outputs(channel: dict, script: dict, topic: str, out_root: Path) -> tuple[Path, Path]:
    slug = channel["channel"]["slug"]
    date = dt.date.today().strftime("%Y%m%d")
    base = f"{date}_{slug}_{slugify(topic)}"
    out_dir = out_root / slug
    out_dir.mkdir(parents=True, exist_ok=True)

    md_path = out_dir / f"{base}.md"
    json_path = out_dir / f"{base}.json"

    md = [
        f"# {script.get('title','(untitled)')}\n",
        f"**Channel:** {channel['channel']['name']}  ",
        f"**Topic:** {topic}  ",
        f"**Target duration:** {script.get('duration_target_min')} min  ",
        f"**Word target:** {script.get('word_count_target')}\n",
        f"## Description\n{script.get('description','')}\n",
        f"## Tags\n{', '.join(script.get('tags',[]))}\n",
        f"## Thumbnail concept\n{script.get('thumbnail_concept','')}\n",
        "---",
        "## Narration\n",
    ]
    total_words = 0
    for ch in script.get("chapters", []):
        narration = ch.get("narration", "")
        wc = len(narration.split())
        total_words += wc
        md.append(f"### {ch.get('index')}. {ch.get('title')} (~{wc} words)\n")
        md.append(narration + "\n")
        cues = ch.get("broll_cues", [])
        if cues:
            md.append(f"_b-roll cues:_ {', '.join(cues)}\n")

    cta = script.get("cta", {}).get("narration", "")
    if cta:
        md.append("### CTA\n")
        md.append(cta + "\n")
        total_words += len(cta.split())

    md.append(f"\n---\n_actual word count: {total_words}_\n")
    md_path.write_text("\n".join(md))
    json_path.write_text(json.dumps(script, indent=2, ensure_ascii=False))
    return md_path, json_path


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    ap.add_argument("config", type=Path, help="Path to channel config.yml")
    ap.add_argument("--topic", type=str, help="Topic to write about (default: auto/niche/jev pick)")
    ap.add_argument(
        "--niche-research",
        action="store_true",
        help="Auto-pick a high-RPM topic angle via niche_research (falls back to a random theme; auto-records the chosen topic so the dedup window applies)",
    )
    ap.add_argument(
        "--topic-provider", choices=["auto", "jev"], default="auto",
        help="Topic picker when --topic is absent: auto = random/niche-research (default); "
             "jev = Jev Choice over the theme pool (needs TYPESAFE_API_KEY).",
    )
    ap.add_argument(
        "--provider", choices=["openai", "claude", "anthropic", "openrouter", "fireworks"],
        default=os.environ.get("SCRIPT_PROVIDER", DEFAULT_PROVIDER),
        help="Text LLM provider: openai (default), claude/anthropic, openrouter, or "
             "fireworks (Fireworks AI serverless, DeepSeek V4.1 Flash).",
    )
    ap.add_argument("--model", type=str, default=None, help="Override the provider's default model.")
    ap.add_argument("--validate-topic", action="store_true",
                    help="With --niche-research: score the shortlist on real "
                         "search demand (PAID, ~$0.055/topic)")
    ap.add_argument("--use-competitors", action="store_true",
                    help="With --niche-research: also expand from mined "
                         "competitor outlier titles")
    ap.add_argument("--audience-signals", action="store_true",
                    help="Feed mined competitor comments into the prompt "
                         "(requires ./audience_signals.py --write)")
    ap.add_argument("--cohort-spec", type=Path, default=None,
                    help="Path to a specs/cohort_<channel>.json from ./cohort_spec.py")
    ap.add_argument("--out", type=Path, default=Path("scripts"))
    args = ap.parse_args()
    load_env()

    channel = load_channel(args.config)
    spec_path = Path(channel["format_spec_ref"])
    if not spec_path.is_absolute():
        spec_path = args.config.parent.parent.parent / spec_path
        if not spec_path.exists():
            spec_path = Path(channel["format_spec_ref"])
    spec = load_spec(spec_path)

    if args.topic:
        topic = args.topic
    elif args.topic_provider == "jev":
        topic = choose_topic_via_jev(channel)
    else:
        topic, from_niche = select_topic(
            channel, use_niche_research=args.niche_research,
            validate=args.validate_topic, use_competitors=args.use_competitors)
        if from_niche:
            import niche_research  # sys.modules cache hit: select_topic imported it above
            niche_research.record_topic(
                niche_research.topics_state_path(channel["channel"]["slug"]),
                topic,
                dt.datetime.now(),
            )
    print(f"[1/3] channel={channel['channel']['slug']}  topic={topic!r}")

    signals = None
    if args.audience_signals:
        import audience_signals
        slug = channel["channel"]["slug"]
        signals = audience_signals.load_state(audience_signals.signals_state_path(slug))
        kept = sum(len(signals.get(k) or []) for k in ("objections", "requests", "resonance"))
        if kept:
            print(f"[1b/3] feeding {kept} mined audience signal(s) into the prompt")
        else:
            print("!! --audience-signals: nothing mined yet — run "
                  f"./audience_signals.py channels/{slug}/config.yml --write",
                  file=sys.stderr)
            signals = None

    cohort = None
    if args.cohort_spec:
        import cohort_spec as cohort_spec_mod
        cohort = cohort_spec_mod.load_spec(args.cohort_spec) or None
        if cohort and cohort.get("cohort_size"):
            print(f"[1c/3] applying niche norms measured across "
                  f"{cohort['cohort_size']} videos")
        else:
            print(f"!! --cohort-spec: {args.cohort_spec} is missing or empty — run "
                  "./cohort_spec.py <channel_url> first", file=sys.stderr)
            cohort = None

    model = args.model or {
        "openai": DEFAULT_OPENAI_MODEL,
        "claude": CLAUDE_MODEL,
        "anthropic": CLAUDE_MODEL,
        "openrouter": OPENROUTER_MODEL,
        "fireworks": os.environ.get(FIREWORKS_MODEL_ENV, FIREWORKS_DEFAULT_MODEL),
        "auto": None,
    }.get(args.provider, DEFAULT_OPENAI_MODEL)
    print(f"[2/3] generating with {args.provider}:{model} ...")
    script = generate(channel, spec, topic, signals, cohort,
                      provider=args.provider, model=args.model)

    print("[3/3] writing outputs ...")
    md, jp = write_outputs(channel, script, topic, args.out)
    print(f"\nScript → {md}")
    print(f"JSON   → {jp}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
