"""Typed contracts of the plan stages of the character explainer pipeline (VS-14-004).

``Brief``, ``Claims``, ``Cast`` and ``DialogueScript`` mirror ``$defs/brief``, ``claims``, ``cast`` and
``dialogue_script`` in ``docs/animation-studio/pipeline/contracts.schema.json``. ``Episode`` mirrors
``docs/animation-studio/episode.schema.json``. ``FORMAT`` and ``RETRIES`` mirror the ``format`` block and the
``retries.max`` of each stage in ``character_explainer.pipeline.json``.

The JSON files are the source of truth. ``docs/`` is not shipped in the wheel, so the numbers are repeated here and
``tests/test_anim_contracts.py`` fails when a model, a number or the action list differs from the JSON.

Every model is strict: an unknown key, a wrong type or an out-of-range value is an error. ``to_contract`` gives the
JSON a schema accepts: an optional key that was never set is left out, and a key set to null stays null.
"""

from __future__ import annotations

from typing import Annotated, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, field_validator

from video_studio.illustrate.character import CharacterSheet

Id = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{1,63}$")]
Sha256 = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
HttpsUrl = Annotated[str, StringConstraints(pattern=r"^https://")]
MouthShape = Literal["A", "B", "C", "D", "E", "F", "G", "H", "X"]
MOUTH_SHAPES: tuple[str, ...] = get_args(MouthShape)
Emotion = Literal["neutral", "dry", "surprised", "fearful", "angry", "joyful", "whisper"]
Primitive = Literal[
    "hold",
    "idle",
    "blink",
    "talk",
    "glance",
    "head_tilt",
    "walk",
    "point",
    "pick_up",
    "drop",
    "shake",
    "squash",
    "jump",
    "recoil",
]
ShotType = Literal["wide", "medium", "closeup", "insert", "over_shoulder"]
ACTION_PRIMITIVES: tuple[str, ...] = get_args(Primitive)
SHOT_TYPES: tuple[str, ...] = get_args(ShotType)
EMOTIONS: tuple[str, ...] = get_args(Emotion)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    def to_contract(self) -> dict:
        """The model as the JSON its schema accepts."""
        return self.model_dump(mode="json", exclude_unset=True)


def problems_of(exc: ValidationError) -> list[str]:
    """One plain sentence per validation error: where it is and what is wrong."""
    out = []
    for error in exc.errors(include_url=False, include_context=False, include_input=False):
        where = "/".join(str(part) for part in error["loc"]) or "the reply"
        out.append(f"{where}: {error['msg']}")
    return out


# --- format numbers and retries (character_explainer.pipeline.json) ----------------------------------------------


class Range(_Strict):
    min: int
    target: int
    max: int

    def holds(self, value: float) -> bool:
        return self.min <= value <= self.max


class Canvas(_Strict):
    width: int = Field(ge=480, le=7680)
    height: int = Field(ge=480, le=4320)


class ShotLimits(_Strict):
    count: Range
    max_duration_s: int


class Format(BaseModel):
    """The measured shape of the target format. Keys of the JSON block that no plan stage reads are ignored."""

    model_config = ConfigDict(extra="ignore", strict=True)

    canvas: Canvas
    fps: int
    duration_s: Range
    shots: ShotLimits
    words: Range
    speaking_roles: Range


FORMAT = Format(
    canvas=Canvas(width=1920, height=1080),
    fps=24,
    duration_s=Range(min=90, target=150, max=240),
    shots=ShotLimits(count=Range(min=24, target=37, max=60), max_duration_s=20),
    words=Range(min=220, target=350, max=520),
    speaking_roles=Range(min=2, target=6, max=8),
)
# retries.max of each plan stage: a stage makes 1 + this many attempts.
RETRIES: dict[str, int] = {"brief": 2, "research": 2, "cast": 2, "script": 3, "shotplan": 3}
# Run settings a plan stage reads when the caller gives none (the `params` defaults of the pipeline JSON).
DEFAULT_AUDIENCE = "curious adults and teens"
DEFAULT_SHOW_ID = "default_show"
DEFAULT_LANGUAGE = "en"


# --- brief, claims, cast, dialogue script (contracts.schema.json) -------------------------------------------------


class Brief(_Strict):
    topic: str = Field(min_length=3)
    audience: str = Field(min_length=3)
    goal: str = Field(min_length=3)
    tone: str = Field(min_length=3)
    length_s: int = Field(ge=30, le=300)
    key_message: str = Field(min_length=3)
    process_steps: list[Annotated[str, StringConstraints(min_length=3)]] = Field(min_length=3, max_length=12)


class Claim(_Strict):
    id: Id
    text: str = Field(min_length=5)
    source_url: HttpsUrl
    checked: bool


class Claims(_Strict):
    claims: list[Claim] = Field(min_length=1)

    def by_id(self) -> dict[str, Claim]:
        return {c.id: c for c in self.claims}


class CastCharacter(_Strict):
    id: Id
    name: str = Field(min_length=1)
    stands_for: str = Field(min_length=2)
    personality: str = Field(min_length=3)
    design: str = Field(min_length=10)
    voice_profile_id: str = Field(min_length=2)
    is_new: bool


class CastLocation(_Strict):
    id: Id
    description: str = Field(min_length=10)
    is_new: bool


class Cast(_Strict):
    show_id: Id
    characters: list[CastCharacter] = Field(min_length=2, max_length=10)
    locations: list[CastLocation] = Field(min_length=1, max_length=10)
    doodle_sheet: CharacterSheet | None = None


class ScriptLine(_Strict):
    line_id: Id
    speaker_id: Id
    text: str = Field(min_length=1, max_length=700)
    emotion: Emotion
    claims: list[Id]
    stage_direction: str | None = None

    @field_validator("stage_direction")
    @classmethod
    def _no_null(cls, value: str | None) -> str | None:
        if value is None:
            raise ValueError("leave stage_direction out when there is none; null is not allowed")
        return value


class ScriptScene(_Strict):
    id: Id
    location_id: Id
    purpose: str = Field(min_length=5)
    lines: list[ScriptLine]


class DialogueScript(_Strict):
    title: str = Field(min_length=1, max_length=120)
    word_count: int = Field(ge=1)
    scenes: list[ScriptScene] = Field(min_length=2)

    def lines(self) -> list[tuple[ScriptScene, ScriptLine]]:
        return [(scene, line) for scene in self.scenes for line in scene.lines]


def count_words(text: str) -> int:
    return len(text.split())


# --- voice, timing, background, approval, validation (contracts.schema.json) --------------------------------------


class FileRef(_Strict):
    path: str
    sha256: Sha256


class VoiceLine(_Strict):
    line_id: Id
    speaker_id: Id
    voice_profile_id: str
    provider: str
    wav: FileRef
    duration_ms: int = Field(ge=1)
    cost_usd: float | None = Field(default=None, ge=0)

    @field_validator("cost_usd")
    @classmethod
    def _no_null_cost(cls, value: float | None) -> float | None:
        if value is None:
            raise ValueError("leave cost_usd out when there is none; null is not allowed")
        return value


class VoiceManifest(_Strict):
    sample_rate_hz: int = Field(ge=16000)
    lines: list[VoiceLine] = Field(min_length=1)


class TimedWord(_Strict):
    word: str
    start_ms: int = Field(ge=0)
    end_ms: int = Field(ge=0)


class VisemeCue(_Strict):
    frame: int = Field(ge=0)
    shape: MouthShape


class TimingLine(_Strict):
    line_id: Id
    start_frame: int = Field(ge=0)
    duration_frames: int = Field(ge=1)
    words: list[TimedWord]
    visemes: list[VisemeCue]


class Timing(_Strict):
    fps: Literal[24, 25, 30, 60]
    lines: list[TimingLine]


class BackgroundManifest(_Strict):
    location_id: Id
    image: FileRef
    width: int = Field(ge=480)
    height: int = Field(ge=480)
    provider: str
    cost_usd: float | None = Field(default=None, ge=0)
    rights: Rights

    @field_validator("cost_usd")
    @classmethod
    def _no_null_cost(cls, value: float | None) -> float | None:
        if value is None:
            raise ValueError("leave cost_usd out when there is none; null is not allowed")
        return value


class Approval(_Strict):
    gate: Id
    decision: Literal["approved", "changes_requested", "rejected"]
    reviewer_id: str = Field(min_length=1)
    subject_sha256: Sha256
    decided_at: str
    feedback: str | None = None

    @field_validator("feedback")
    @classmethod
    def _no_null_feedback(cls, value: str | None) -> str | None:
        if value is None:
            raise ValueError("leave feedback out when there is none; null is not allowed")
        return value


class ValidationReport(_Strict):
    ok: bool
    episode_sha256: Sha256
    errors: list[str]


# --- episode (episode.schema.json) --------------------------------------------------------------------------------


class Rights(_Strict):
    basis: Literal["original", "licensed", "public_domain"]
    record_id: str = Field(min_length=3)
    human_checked: bool


class Asset(_Strict):
    id: Id
    kind: Literal["background", "rig", "prop", "music", "sfx", "thumbnail", "overlay"]
    storage_ref: str = Field(min_length=5)
    content_hash_sha256: Sha256 | None = None
    rights: Rights


class EpisodeCharacter(_Strict):
    id: Id
    name: str = Field(min_length=1)
    rig_asset_id: Id
    voice_profile_id: str = Field(min_length=2)
    description: str | None = None

    @field_validator("description")
    @classmethod
    def _no_null(cls, value: str | None) -> str | None:
        if value is None:
            raise ValueError("leave description out when there is none; null is not allowed")
        return value


class Camera(_Strict):
    shot_type: ShotType
    zoom_start: float = Field(ge=0.5, le=3)
    zoom_end: float = Field(ge=0.5, le=3)
    pan_x: float | None = Field(default=None, ge=-1, le=1)
    pan_y: float | None = Field(default=None, ge=-1, le=1)

    @field_validator("pan_x", "pan_y")
    @classmethod
    def _no_null(cls, value: float | None) -> float | None:
        if value is None:
            raise ValueError("leave the pan out when there is none; null is not allowed")
        return value


class Action(_Strict):
    actor_id: Id
    primitive: Primitive
    start_frame: int = Field(ge=0)
    duration_frames: int = Field(ge=1)
    params: dict[str, bool | int | float | str] | None = None

    @field_validator("params")
    @classmethod
    def _no_null(cls, value: dict | None) -> dict | None:
        if value is None:
            raise ValueError("leave params out when there are none; null is not allowed")
        return value


class Dialogue(_Strict):
    line_id: Id
    speaker_id: Id
    text: str = Field(min_length=1, max_length=700)
    start_frame: int = Field(ge=0)
    duration_frames: int = Field(ge=1)
    emotion: Emotion
    audio_ref: str | None
    viseme_ref: str | None = None


class Sound(_Strict):
    asset_id: Id
    start_frame: int = Field(ge=0)
    duration_frames: int = Field(ge=1)
    gain_db: float = Field(ge=-80, le=12)


def _unique(values: list[str]) -> list[str]:
    if len(set(values)) != len(values):
        raise ValueError("items must be unique")
    return values


class Shot(_Strict):
    shot_id: Id
    start_frame: int = Field(ge=0)
    duration_frames: int = Field(ge=1)
    background_asset_id: Id
    camera: Camera
    characters_present: list[Id]
    prop_asset_ids: list[Id] | None = None
    actions: list[Action]
    dialogue: list[Dialogue]
    sounds: list[Sound]
    story_purpose: str = Field(min_length=5)
    editor_notes: str | None = None

    @field_validator("characters_present")
    @classmethod
    def _present(cls, value: list[str]) -> list[str]:
        return _unique(value)

    @field_validator("prop_asset_ids")
    @classmethod
    def _props(cls, value: list[str] | None) -> list[str]:
        if value is None:
            raise ValueError("leave prop_asset_ids out when there are none; null is not allowed")
        return _unique(value)

    @field_validator("editor_notes")
    @classmethod
    def _no_null(cls, value: str | None) -> str | None:
        if value is None:
            raise ValueError("leave editor_notes out when there are none; null is not allowed")
        return value


class Publication(_Strict):
    description: str = Field(max_length=5000)
    audience: Literal["not_made_for_kids", "made_for_kids", "review_required"]
    disclosure_review: Literal["pending", "not_required_reviewed", "disclosure_required"]
    human_release_approved: bool
    tags: list[Annotated[str, StringConstraints(min_length=1, max_length=60)]] | None = Field(
        default=None, max_length=20
    )
    thumbnail_asset_id: Id | None = None

    @field_validator("tags")
    @classmethod
    def _no_null(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            raise ValueError("leave tags out when there are none; null is not allowed")
        return value


class CreativeReview(_Strict):
    originality_notes: str | None = None
    brand_safety_notes: str | None = None
    reviewer_id: str | None = None
    approved_at: str | None = None

    @field_validator("originality_notes", "brand_safety_notes")
    @classmethod
    def _no_null(cls, value: str | None) -> str | None:
        if value is None:
            raise ValueError("leave the note out when there is none; null is not allowed")
        return value


class Episode(_Strict):
    schema_version: Literal["1.0.0"]
    show_id: Id
    episode_id: Id
    version: int = Field(ge=1)
    status: Literal[
        "draft",
        "script_approved",
        "shotplan_approved",
        "assets_approved",
        "audio_approved",
        "rendered",
        "qa_pass",
        "human_approved",
        "published",
    ]
    format: Literal["short", "long"]
    title: str = Field(min_length=3, max_length=150)
    logline: str | None = Field(default=None, min_length=10, max_length=1000)
    language: Annotated[str, StringConstraints(pattern=r"^[a-z]{2}(-[A-Z]{2})?$")]
    fps: Literal[24, 25, 30, 60]
    canvas: Canvas
    duration_frames: int = Field(ge=30)
    show_bible_version: str = Field(min_length=1)
    assets: list[Asset] = Field(min_length=1)
    characters: list[EpisodeCharacter] = Field(min_length=1)
    shots: list[Shot] = Field(min_length=1)
    publication: Publication
    creative_review: CreativeReview | None = None

    @field_validator("logline", "creative_review")
    @classmethod
    def _no_null(cls, value: object) -> object:
        if value is None:
            raise ValueError("leave the key out when there is no value; null is not allowed")
        return value


def episode_problems(episode: Episode) -> list[str]:
    """Every broken reference or timeline rule of an episode, as plain sentences. An empty list means the episode
    also passes ``verify_episode_references`` of ``docs/animation-studio/verify_kit.py``: the tests run both on the
    same episodes. That function stops at the first error; a retry needs all of them."""
    out: list[str] = []
    assets = {a.id: a for a in episode.assets}
    characters = {c.id for c in episode.characters}
    out += [f"asset id {i} is used twice" for i in _twice([a.id for a in episode.assets])]
    out += [f"character id {i} is used twice" for i in _twice([c.id for c in episode.characters])]
    out += [f"shot id {i} is used twice" for i in _twice([s.shot_id for s in episode.shots])]
    for character in episode.characters:
        rig = assets.get(character.rig_asset_id)
        if rig is None:
            out.append(f"character {character.id}: rig asset {character.rig_asset_id} is missing")
        elif rig.kind != "rig":
            out.append(f"character {character.id}: asset {character.rig_asset_id} is not a rig")
    expected = 0
    seen_lines: set[str] = set()
    for shot in sorted(episode.shots, key=lambda s: s.start_frame):
        sid, start, end = shot.shot_id, shot.start_frame, shot.start_frame + shot.duration_frames
        if start != expected:
            out.append(f"{sid}: starts at frame {start}, but the shot before it ends at frame {expected}")
        if end > episode.duration_frames:
            out.append(f"{sid}: ends after the episode does")
        expected = end
        background = assets.get(shot.background_asset_id)
        if background is None:
            out.append(f"{sid}: background {shot.background_asset_id} is missing")
        elif background.kind != "background":
            out.append(f"{sid}: asset {shot.background_asset_id} is not a background")
        present = set(shot.characters_present)
        out += [f"{sid}: character {c} is not in the episode" for c in sorted(present - characters)]
        for prop in shot.prop_asset_ids or []:
            if prop not in assets:
                out.append(f"{sid}: prop {prop} is missing")
            elif assets[prop].kind not in ("prop", "overlay"):
                out.append(f"{sid}: asset {prop} is not a prop")
        for action in shot.actions:
            if action.actor_id not in present:
                out.append(f"{sid}: {action.actor_id} acts ({action.primitive}) but is not in the shot")
            if not start <= action.start_frame < action.start_frame + action.duration_frames <= end:
                out.append(f"{sid}: action {action.primitive} of {action.actor_id} is outside the shot")
        for line in shot.dialogue:
            if line.line_id in seen_lines:
                out.append(f"line id {line.line_id} is used twice")
            seen_lines.add(line.line_id)
            if line.speaker_id not in present:
                out.append(f"{sid}: {line.speaker_id} speaks line {line.line_id} but is not in the shot")
            if not start <= line.start_frame < line.start_frame + line.duration_frames <= end:
                out.append(f"{sid}: line {line.line_id} is outside the shot")
        for sound in shot.sounds:
            if sound.asset_id not in assets:
                out.append(f"{sid}: sound {sound.asset_id} is missing")
            elif assets[sound.asset_id].kind not in ("sfx", "music"):
                out.append(f"{sid}: asset {sound.asset_id} is not a sound")
            if not start <= sound.start_frame < sound.start_frame + sound.duration_frames <= end:
                out.append(f"{sid}: sound {sound.asset_id} is outside the shot")
    if expected != episode.duration_frames:
        out.append(f"the shots end at frame {expected}, but the episode has {episode.duration_frames} frames")
    thumbnail = episode.publication.thumbnail_asset_id
    if thumbnail is not None:
        if thumbnail not in assets:
            out.append(f"thumbnail asset {thumbnail} is missing")
        elif assets[thumbnail].kind != "thumbnail":
            out.append(f"asset {thumbnail} is not a thumbnail")
    released = episode.status in ("human_approved", "published")
    if episode.status in ("assets_approved", "audio_approved", "rendered", "qa_pass", "human_approved", "published"):
        for asset in episode.assets:
            if not asset.rights.human_checked:
                out.append(f"asset {asset.id}: its rights were not checked by a person")
            if asset.content_hash_sha256 is None:
                out.append(f"asset {asset.id}: it has no content hash")
    if released and not episode.publication.human_release_approved:
        out.append("the episode is released, but no person approved the release")
    if episode.publication.human_release_approved and not released:
        out.append("the release is approved, but the episode status is not human_approved or published")
    return out


def _twice(values: list[str]) -> list[str]:
    return sorted({v for v in values if values.count(v) > 1})
