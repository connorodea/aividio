"""The style catalog (UPS-696): the AI video models, the video types and the reference clips that the gallery and the
agent both read. Shared by every tenant, so it holds no tenant data.

- MODELS: each model or engine, with `wired` = True only when a call path exists in this repo today (the AI-video
  providers in providers/ or the effects pack for FilmFusion). Server settings such as keys still decide whether a
  wired model actually runs on a given server.
- TYPES: plain-word video types derived from the built-in templates (video_studio.templates). A type made from a
  template that does not exist is dropped, never invented.
- Reference clips: committed in assets/catalog-references.json. Empty by default; a clip is only listed once a real
  file or URL and its cost are added. No sample is ever faked.
"""

import json
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from video_studio.templates import TEMPLATES

REFERENCES_PATH = Path(__file__).parent / "assets" / "catalog-references.json"


class Model(BaseModel, frozen=True):
    id: str
    name: str
    vendor: str
    kind: Literal["ai-video", "engine"]
    wired: bool
    strengths: str


MODELS: tuple[Model, ...] = (
    Model(
        id="wan-video/wan-2.2-i2v-fast",
        name="Wan 2.2 Fast",
        vendor="Wan, via Replicate",
        kind="ai-video",
        wired=True,
        strengths="Brings a still picture to life as a short clip (the default). About 5 cents a clip at 480p.",
    ),
    Model(
        id="fal-ai/ltx-video",
        name="LTX-Video",
        vendor="Lightricks, via fal.ai",
        kind="ai-video",
        wired=True,
        strengths="Makes a short clip from a written description alone.",
    ),
    Model(
        id="alibaba/happywan",
        name="HappyWan",
        vendor="Alibaba, via Protoface",
        kind="ai-video",
        wired=True,
        strengths="Generates video with sound from text, animates frames, edits clips, and follows media references.",
    ),
    Model(
        id="filmfusion",
        name="FilmFusion",
        vendor="Video Studio",
        kind="engine",
        wired=True,
        strengths=(
            "Film look for any style: color grade, film grain, film-burn cuts, sound effects and a music bed. "
            "Needs the effects pack on the server."
        ),
    ),
    Model(
        id="animationunlimited",
        name="AnimationUnlimited",
        vendor="Private generator (not bundled)",
        kind="engine",
        wired=False,
        strengths=(
            "Animated long videos made from one topic. Not set up on this server: it needs a private "
            "generator and its keys."
        ),
    ),
)
MODEL_IDS = frozenset(m.id for m in MODELS)


class VideoType(BaseModel, frozen=True):
    id: str = Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    name: str = Field(min_length=1, max_length=64)
    description: str = Field(min_length=1, max_length=200)
    templates: tuple[str, ...] = Field(min_length=1, description="Template ids; the first is the default")

    @property
    def default_template(self) -> str:
        return self.templates[0]


# (id, plain name, plain description, template ids). Derived from TEMPLATES, never invented.
TYPE_SPECS: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    ("shorts", "Short clip", "Phone-first clips: a few big words at a time, quick cuts.", ("karaoke", "bold")),
    ("explainer", "Explainer", "Calm narration with clear captions, for how-tos and lessons.", ("calm", "minimal")),
    ("faceless", "Voice-over with clips", "No face on camera: a narrator reads over clips.", ("bold", "calm")),
    ("documentary", "Documentary", "Quiet, film-look storytelling with warm grain.", ("vintage-film", "minimal")),
    ("product", "Product or ad", "A trailer-style promo with a bold look and a music bed.", ("cinematic", "bold")),
    ("retro", "Retro home video", "Tape noise, glitch cuts and nostalgic colors.", ("vhs", "vintage-film")),
)


def derive_types(specs, templates) -> tuple[VideoType, ...]:
    """Keep each spec whose templates all exist; a spec that names a missing template is dropped."""
    kept = []
    for type_id, name, description, template_ids in specs:
        if template_ids and all(t in templates for t in template_ids):
            kept.append(VideoType(id=type_id, name=name, description=description, templates=tuple(template_ids)))
    return tuple(kept)


TYPES: tuple[VideoType, ...] = derive_types(TYPE_SPECS, TEMPLATES)
TYPE_IDS = frozenset(t.id for t in TYPES)


class Reference(BaseModel, frozen=True):
    """A real example clip. Needs a file or a https URL, and the model and type it was made with."""

    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=80)
    model: str
    type: str
    prompt: str = Field(min_length=1, max_length=1000)
    cost_usd: float = Field(ge=0, le=50)
    created_at: datetime
    file: str | None = Field(default=None, min_length=1, max_length=500)
    url: str | None = Field(default=None, min_length=1, max_length=2048, pattern=r"^https://\S+$")

    @field_validator("model")
    @classmethod
    def _known_model(cls, v: str) -> str:
        if v not in MODEL_IDS:
            raise ValueError(f"unknown model {v!r}")
        return v

    @field_validator("type")
    @classmethod
    def _known_type(cls, v: str) -> str:
        if v not in TYPE_IDS:
            raise ValueError(f"unknown video type {v!r}")
        return v

    @model_validator(mode="after")
    def _has_media(self) -> "Reference":
        if self.file is None and self.url is None:
            raise ValueError("a reference clip needs a file or a url")
        return self


def load_references(path: Path = REFERENCES_PATH) -> tuple[Reference, ...]:
    """The reference clips on disk; a missing file means none. A bad entry is a ValueError, never skipped silently."""
    if not path.is_file():
        return ()
    data = json.loads(path.read_text(encoding="utf-8"))
    rows = data.get("references")
    if not isinstance(rows, list):
        raise ValueError("catalog references file must hold a 'references' list")
    return tuple(Reference.model_validate(row) for row in rows)


def list_models() -> list[dict]:
    return [m.model_dump() for m in MODELS]


def _type(type_id: str) -> VideoType:
    for video_type in TYPES:
        if video_type.id == type_id:
            return video_type
    raise KeyError(f"No style called {type_id!r}. Run `video-studio styles` to see the list.")


def _summary(video_type: VideoType) -> dict:
    return {
        "id": video_type.id,
        "name": video_type.name,
        "description": video_type.description,
        "templates": list(video_type.templates),
        "default_template": video_type.default_template,
    }


def list_types() -> list[dict]:
    return [_summary(t) for t in TYPES]


def _newest_first(refs) -> list[dict]:
    rows = sorted(refs, key=lambda r: r.created_at, reverse=True)
    return [r.model_dump(mode="json") for r in rows]


def type_detail(type_id: str, references) -> dict:
    """One type: its templates, its own reference clips, and "more like this".

    More like this = clips of other types made with the same models as this type's clips, so a user sees
    what else a model can do. Clips already listed are not repeated.
    """
    video_type = _type(type_id)
    refs = list(references)
    own = [r for r in refs if r.type == type_id]
    own_ids = {r.id for r in own}
    models = {r.model for r in own}
    more = [r for r in refs if r.id not in own_ids and r.model in models]
    return {
        **_summary(video_type),
        "templates": [{"id": tid, "name": TEMPLATES[tid].name} for tid in video_type.templates],
        "references": _newest_first(own),
        "more_like_this": _newest_first(more),
    }


def make_like(type_id: str, topic: str | None = None) -> dict:
    """A ready-to-send prompt in plain words for a new video of this type."""
    video_type = _type(type_id)
    template = TEMPLATES[video_type.default_template]
    about = topic.strip() if topic and topic.strip() else "your subject"
    prompt = (
        f"Make a video in the {video_type.name} style about {about}. {video_type.description} "
        f"Use the {template.name} look. Keep the captions short and plain."
    )
    return {"type": video_type.id, "template": template.id, "prompt": prompt}


__all__ = [
    "MODELS",
    "TYPES",
    "Model",
    "Reference",
    "VideoType",
    "derive_types",
    "list_models",
    "list_types",
    "load_references",
    "make_like",
    "type_detail",
]
