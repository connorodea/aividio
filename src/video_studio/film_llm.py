"""Model calls for the film workflow, routed through the existing OpenRouter/director provider config.

Defaults strictly to `settings.openrouter_model` (anthropic/claude-haiku-5.5) for text stages and
`settings.director_vision_model` for reading channel reference screenshots. Never hard-codes expensive models.
Tests stub `get_chat` or pass a `Chat` implementation directly.
"""

from __future__ import annotations

from typing import Any

from video_studio import style_bible
from video_studio.config import Settings
from video_studio.db import Film
from video_studio.director.llm import Chat
from video_studio.film import (
    FilmIdea,
    FilmIdeasPayload,
    FilmScene,
    FilmScenePlan,
    FilmThumbnailConcept,
    FilmThumbnailsPayload,
    FilmTitlesPayload,
    enforce_text_rules,
    parse_film_scenes,
)
from video_studio.providers.base import ProviderError
from video_studio.research.llm import Budget, OpenRouterChat

IDEAS_SYSTEM = (
    "You are an animated short-film development producer. Inspect the reference channel screenshot (if provided) "
    "to understand the audience tone and visual niche, then invent 10 ORIGINAL animated film ideas using different "
    "stories from anything shown in the image. Every film has NO voiceover — it communicates purely through visuals "
    "and concise text on screen. Keep each summary to 2 or 3 tight sentences. If an idea draws on real historical "
    "or true-story events, set true_story=true and fact_check_required=true and list the key facts to verify in "
    "fact_check_notes. Return strict JSON matching the schema."
)

PLAN_SYSTEM = (
    "You are a film director designing a no-voiceover, text-on-screen animated film drawn in code. "
    "Write a concrete scene-by-scene list obeying the active style bible. Every scene must specify: id (sc1, sc2...), "
    "duration_s, kind (calm|montage|closeup|title_card), visual (concrete staging, lighting source, character posture "
    "and props), camera, narrator_text (short on-screen text respecting the max word count), optional dialogue_text, "
    "optional hud_day / hud_pop, procedural sfx from [whoosh, pop, hit, typewriter, ui_click, riser], impact_flash, "
    "has_shadow, and prop_label. End with a title_card scene. Return strict JSON matching the schema."
)

REVISE_SYSTEM = (
    "You revise an existing no-voiceover animated film scene list from plain-English director notes. "
    "Keep everything that already works, apply every requested change faithfully, obey the active style bible's "
    "word limits and pacing, and return the complete updated scene list as strict JSON."
)

THUMBNAILS_SYSTEM = (
    "You design 3 distinct 1280x720 YouTube thumbnail concepts for an animated film using the same characters and "
    "visual style as the film. Each thumbnail MUST have bold text of AT MOST 3 WORDS (never 4+ words). "
    "Return strict JSON with exactly 3 thumbnails."
)

TITLES_SYSTEM = (
    "You write 5 distinct, compelling, honest YouTube title ideas for a short no-voiceover animated film. "
    "Avoid generic clickbait. Return strict JSON with exactly 5 titles."
)


def _film_ctx(film: Film | dict[str, Any]) -> tuple[str, str, str, dict[str, Any], int, list[FilmScene]]:
    if isinstance(film, Film):
        return (
            film.title,
            film.idea,
            film.style_id,
            dict(film.style_bible or {}),
            int(film.revision),
            parse_film_scenes(film.scene_plan or []),
        )
    return (
        str(film["title"]),
        str(film["idea"]),
        str(film.get("style_id", "flat_design")),
        dict(film.get("style_bible") or {}),
        int(film.get("revision", 1)),
        parse_film_scenes(film.get("scenes") or film.get("scene_plan") or []),
    )


def get_chat(settings: Settings) -> Chat:
    """Build the OpenRouter structured-output client using the existing repo provider config."""
    if not settings.openrouter_api_key:
        raise ProviderError(
            "film model calls require VS_OPENROUTER_API_KEY (or a configured OpenRouter provider)",
            retryable=False,
        )
    return OpenRouterChat(settings.openrouter_api_key)


def text_model(settings: Settings) -> str:
    """Always use the configured lightweight text model (defaults to anthropic/claude-haiku-5.5)."""
    return settings.openrouter_model or settings.director_writer_model


def vision_model(settings: Settings) -> str:
    """Use the configured director vision model for reading reference screenshots."""
    return settings.director_vision_model or text_model(settings)


def generate_film_ideas(
    settings: Settings,
    *,
    reference_image: bytes | None = None,
    topic_hint: str = "",
    style_bible_in: dict[str, Any] | None = None,
    count: int = 10,
    chat: Chat | None = None,
) -> list[FilmIdea]:
    client = chat or get_chat(settings)
    budget = Budget(max_usd=settings.director_max_usd_per_job, max_seconds=120.0)
    bible_text = style_bible.director_prompt_block(style_bible_in)
    user_parts = [f"Generate exactly {count} distinct 2-3 line film ideas for a no-voiceover animated channel."]
    if topic_hint:
        user_parts.append(f"Topic / niche direction: {topic_hint}")
    if reference_image is not None:
        user_parts.append(
            "A reference screenshot of popular channel thumbnails is attached. Match the audience appeal and format "
            "energy, but invent completely different stories."
        )
    if bible_text:
        user_parts.append(bible_text)
    model = vision_model(settings) if reference_image is not None else text_model(settings)
    images = [reference_image] if reference_image is not None else None
    payload = client.structured(
        "film:ideas",
        model,
        IDEAS_SYSTEM,
        "\n\n".join(user_parts),
        FilmIdeasPayload,
        budget,
        temperature=0.7,
        images=images,
    )
    out: list[FilmIdea] = []
    for idx, idea in enumerate(payload.ideas[:count], start=1):
        fc = bool(idea.fact_check_required or idea.true_story)
        out.append(idea.model_copy(update={"index": idx, "fact_check_required": fc}))
    return out


def plan_film_scenes(
    settings: Settings,
    *,
    idea: str,
    title: str | None = None,
    style_bible_in: dict[str, Any] | None = None,
    duration_s: int | None = None,
    chat: Chat | None = None,
) -> FilmScenePlan:
    client = chat or get_chat(settings)
    budget = Budget(max_usd=settings.director_max_usd_per_job, max_seconds=120.0)
    cfg = style_bible.parse_style_bible(style_bible_in)
    target_s = duration_s or cfg.min_duration_s
    bible_text = style_bible.director_prompt_block(style_bible_in)
    user = (
        f"Film idea: {idea}\n"
        + (f"Working title: {title}\n" if title else "")
        + f"Target total duration: ~{target_s} seconds (no voiceover, text on screen only).\n"
        + (f"\n{bible_text}" if bible_text else "")
    )
    plan = client.structured(
        "film:plan",
        text_model(settings),
        PLAN_SYSTEM,
        user,
        FilmScenePlan,
        budget,
        temperature=0.5,
    )
    return FilmScenePlan(title=title or plan.title, scenes=enforce_text_rules(plan.scenes, cfg))


def revise_film_scenes(
    settings: Settings,
    *,
    film: Film | dict[str, Any],
    notes: str,
    chat: Chat | None = None,
) -> FilmScenePlan:
    title, idea, _style_id, bible_dict, revision, scenes = _film_ctx(film)
    client = chat or get_chat(settings)
    budget = Budget(max_usd=settings.director_max_usd_per_job, max_seconds=120.0)
    bible_text = style_bible.director_prompt_block({"name": title, "config": bible_dict})
    current_json = FilmScenePlan(title=title, scenes=scenes).model_dump_json()
    user = (
        f"Film idea: {idea}\n"
        f"Current scenes (revision {revision}):\n{current_json}\n\n"
        f"Director revision notes:\n{notes}\n\n" + bible_text
    )
    revised = client.structured(
        "film:revise",
        text_model(settings),
        REVISE_SYSTEM,
        user,
        FilmScenePlan,
        budget,
        temperature=0.4,
    )
    return FilmScenePlan(
        title=revised.title,
        scenes=enforce_text_rules(revised.scenes, bible_dict),
    )


def generate_thumbnail_concepts(
    settings: Settings,
    *,
    film: Film | dict[str, Any],
    chat: Chat | None = None,
) -> list[FilmThumbnailConcept]:
    title, idea, style_id, _bible_dict, _rev, scenes = _film_ctx(film)
    client = chat or get_chat(settings)
    budget = Budget(max_usd=settings.director_max_usd_per_job, max_seconds=90.0)
    scenes_brief = "; ".join(f"{s.id}: {s.narrator_text or s.visual[:60]}" for s in scenes[:8])
    user = (
        f"Film title: {title}\n"
        f"Film idea: {idea}\n"
        f"Style: {style_id}\n"
        f"Key scenes: {scenes_brief}\n"
        "Create 3 distinct 1280x720 thumbnail concepts with <= 3 words of text each."
    )
    payload = client.structured(
        "film:thumbnails",
        text_model(settings),
        THUMBNAILS_SYSTEM,
        user,
        FilmThumbnailsPayload,
        budget,
        temperature=0.6,
    )
    return [c.model_copy(update={"index": i}) for i, c in enumerate(payload.thumbnails[:3], start=1)]


def generate_film_titles(
    settings: Settings,
    *,
    film: Film | dict[str, Any],
    chat: Chat | None = None,
) -> list[str]:
    title, idea, style_id, _bible_dict, _rev, scenes = _film_ctx(film)
    client = chat or get_chat(settings)
    budget = Budget(max_usd=settings.director_max_usd_per_job, max_seconds=90.0)
    scenes_brief = "; ".join(f"{s.id}: {s.narrator_text or s.visual[:60]}" for s in scenes[:8])
    user = (
        f"Film idea: {idea}\n"
        f"Working title: {title}\n"
        f"Style: {style_id}\n"
        f"Scenes summary: {scenes_brief}\n"
        "Give 5 distinct, compelling title ideas."
    )
    payload = client.structured(
        "film:titles",
        text_model(settings),
        TITLES_SYSTEM,
        user,
        FilmTitlesPayload,
        budget,
        temperature=0.7,
    )
    return [t.strip() for t in payload.titles[:5]]


def fallback_thumbnail_concepts(film: Film | dict[str, Any]) -> list[FilmThumbnailConcept]:
    """Offline fallback when thumbnail specs are explicitly generated without a model."""
    title, *_ = _film_ctx(film)
    words = [w for w in title.upper().split() if w]
    short = " ".join(words[:3]) if words else "DAY ONE"
    return [
        FilmThumbnailConcept(index=1, text=short, visual=f"Wide backlit stage frame of {title}"),
        FilmThumbnailConcept(index=2, text="DAY 1", visual=f"Character facing towering shadow for {title}"),
        FilmThumbnailConcept(index=3, text="THE TURN", visual=f"Close-up glowing key prop from {title}"),
    ]


def ensure_non_empty_scenes(scenes: list[FilmScene], title: str) -> list[FilmScene]:
    if scenes:
        return scenes
    return [
        FilmScene(
            id="sc1",
            duration_s=4.0,
            kind="calm",
            visual=f"Opening minimal stage for {title}.",
            narrator_text=title[:60],
            sfx=["whoosh"],
        )
    ]
