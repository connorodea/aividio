"""Bounded media tools for G82 (saved post-production recipes) and G83 (audio spectrogram)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from video_studio import audio_polish, post_recipes
from video_studio.tools.base import Tool, ToolInputError, ToolOutput

_VIDEO_RECIPES = ("cinematic", "vintage", "dark_moody", "film_grain", "letterbox", "vignette", "inspect", "keyframes")


class PostRecipeTool(Tool):
    name = "post-recipe"
    category = "video"
    summary = "Run a saved post-production grade/effect recipe or inspect video quality & keyframes."
    inputs = {"video": "video/*"}
    params_schema = {
        "type": "object",
        "properties": {
            "recipe": {"type": "string", "enum": list(_VIDEO_RECIPES), "default": "cinematic"},
            "strength": {"type": "number", "minimum": 0.05, "maximum": 1.0, "default": 0.5},
            "ratio": {"type": "string", "default": "2.35:1"},
            "count": {"type": "integer", "minimum": 1, "maximum": 30, "default": 6},
        },
        "required": ["recipe"],
    }
    license = "LGPL-2.1-or-later"

    def validate_params(self, params: dict[str, Any]) -> None:
        errors: list[dict[str, str]] = []
        recipe = params.get("recipe", "cinematic")
        if recipe not in _VIDEO_RECIPES:
            errors.append({"path": "params.recipe", "message": f"choose one of {', '.join(_VIDEO_RECIPES)}"})
        if recipe == "letterbox" or "ratio" in params:
            try:
                post_recipes.parse_letterbox_ratio(params.get("ratio", "2.35:1"))
            except ValueError as exc:
                errors.append({"path": "params.ratio", "message": str(exc)})
        if errors:
            raise ToolInputError(errors)

    def validate(self, inputs: dict[str, Path], params: dict[str, Any]) -> None:
        errors: list[dict[str, str]] = []
        if "video" not in inputs or not inputs["video"].is_file():
            errors.append({"path": "inputs.video", "message": "input video file is required"})
        try:
            self.validate_params(params)
        except ToolInputError as exc:
            errors.extend(exc.errors)
        if errors:
            raise ToolInputError(errors)

    def run(self, inputs: dict[str, Path], params: dict[str, Any], out_dir: Path) -> ToolOutput:
        self.validate(inputs, params)
        src = inputs["video"]
        recipe = str(params.get("recipe", "cinematic"))
        out_dir.mkdir(parents=True, exist_ok=True)

        if recipe in ("cinematic", "vintage", "dark_moody"):
            out = post_recipes.apply_grade_recipe(
                src,
                out_dir / f"{recipe}.mp4",
                preset=recipe,
                strength=float(params.get("strength", 1.0)),  # type: ignore[arg-type]
            )
            return ToolOutput(files=[out], data={"recipe": recipe, "output": out.name})
        if recipe == "film_grain":
            out = post_recipes.add_film_grain(
                src, out_dir / "film_grain.mp4", intensity=float(params.get("strength", 0.3))
            )
            return ToolOutput(files=[out], data={"recipe": recipe, "output": out.name})
        if recipe == "letterbox":
            out = post_recipes.add_letterbox(src, out_dir / "letterbox.mp4", ratio=str(params.get("ratio", "2.35:1")))
            return ToolOutput(files=[out], data={"recipe": recipe, "output": out.name})
        if recipe == "vignette":
            out = post_recipes.add_vignette(src, out_dir / "vignette.mp4", strength=float(params.get("strength", 0.5)))
            return ToolOutput(files=[out], data={"recipe": recipe, "output": out.name})
        if recipe == "inspect":
            report = post_recipes.inspect_video_quality(src)
            return ToolOutput(files=[], data=report.to_dict())
        # keyframes — write directly into out_dir root so job file links resolve without subdirectories
        kf = post_recipes.extract_keyframe_report(src, out_dir, count=int(params.get("count", 6)))
        return ToolOutput(files=[Path(f.path) for f in kf.frames], data=kf.to_dict())


class PostTransitionTool(Tool):
    name = "post-transition"
    category = "video"
    summary = "Join two video clips with a saved glitch, zoom, or whip-pan transition."
    inputs = {"video_a": "video/*", "video_b": "video/*"}
    params_schema = {
        "type": "object",
        "properties": {
            "kind": {"type": "string", "enum": list(post_recipes.TRANSITION_XFADE_MAP), "default": "glitch"},
            "duration_s": {"type": "number", "minimum": 0.1, "maximum": 3.0, "default": 0.5},
        },
    }
    license = "LGPL-2.1-or-later"

    def validate(self, inputs: dict[str, Path], params: dict[str, Any]) -> None:
        errors: list[dict[str, str]] = []
        for key in ("video_a", "video_b"):
            if key not in inputs or not inputs[key].is_file():
                errors.append({"path": f"inputs.{key}", "message": f"input {key} file is required"})
        kind = params.get("kind", "glitch")
        if kind not in post_recipes.TRANSITION_XFADE_MAP:
            errors.append(
                {"path": "params.kind", "message": f"choose one of {', '.join(post_recipes.TRANSITION_XFADE_MAP)}"}
            )
        if errors:
            raise ToolInputError(errors)

    def run(self, inputs: dict[str, Path], params: dict[str, Any], out_dir: Path) -> ToolOutput:
        self.validate(inputs, params)
        out_dir.mkdir(parents=True, exist_ok=True)
        kind = str(params.get("kind", "glitch"))
        out = post_recipes.create_transition_recipe(
            inputs["video_a"],
            inputs["video_b"],
            out_dir / f"transition_{kind}.mp4",
            kind=kind,  # type: ignore[arg-type]
            duration_s=float(params.get("duration_s", 0.5)),
        )
        return ToolOutput(files=[out], data={"kind": kind, "output": out.name})


class PostSplitScreenTool(Tool):
    name = "post-split-screen"
    category = "video"
    summary = "Compose two video clips side-by-side (vertical) or stacked top-bottom (horizontal)."
    inputs = {"left": "video/*", "right": "video/*"}
    params_schema = {
        "type": "object",
        "properties": {
            "style": {"type": "string", "enum": ["vertical", "horizontal"], "default": "vertical"},
            "width": {"type": "integer", "minimum": 64, "maximum": 3840},
            "height": {"type": "integer", "minimum": 64, "maximum": 3840},
        },
    }
    license = "LGPL-2.1-or-later"

    def validate(self, inputs: dict[str, Path], params: dict[str, Any]) -> None:
        errors: list[dict[str, str]] = []
        for key in ("left", "right"):
            if key not in inputs or not inputs[key].is_file():
                errors.append({"path": f"inputs.{key}", "message": f"input {key} file is required"})
        style = params.get("style", "vertical")
        if style not in ("vertical", "horizontal"):
            errors.append({"path": "params.style", "message": "style must be 'vertical' or 'horizontal'"})
        if errors:
            raise ToolInputError(errors)

    def run(self, inputs: dict[str, Path], params: dict[str, Any], out_dir: Path) -> ToolOutput:
        self.validate(inputs, params)
        out_dir.mkdir(parents=True, exist_ok=True)
        style = str(params.get("style", "vertical"))
        out = post_recipes.create_split_screen(
            inputs["left"],
            inputs["right"],
            out_dir / f"split_{style}.mp4",
            style=style,  # type: ignore[arg-type]
            width=int(params["width"]) if params.get("width") is not None else None,
            height=int(params["height"]) if params.get("height") is not None else None,
        )
        return ToolOutput(files=[out], data={"style": style, "output": out.name})


class PostTitleCardTool(Tool):
    name = "post-title-card"
    category = "video"
    summary = "Generate a styled animated title card MP4 clip."
    inputs: dict[str, str] = {}
    params_schema = {
        "type": "object",
        "properties": {
            "title": {"type": "string", "minLength": 1, "maxLength": 160},
            "subtitle": {"type": "string", "maxLength": 200, "default": ""},
            "duration_s": {
                "type": "number",
                "minimum": post_recipes.MIN_CARD_DURATION_S,
                "maximum": 15.0,
                "default": 2.5,
            },
            "style": {"type": "string", "enum": list(post_recipes.TITLE_CARD_STYLES), "default": "cinematic"},
            "width": {"type": "integer", "minimum": 160, "maximum": 3840, "default": 1920},
            "height": {"type": "integer", "minimum": 160, "maximum": 3840, "default": 1080},
        },
        "required": ["title"],
    }
    license = "LGPL-2.1-or-later"

    def validate_params(self, params: dict[str, Any]) -> None:
        errors: list[dict[str, str]] = []
        title = str(params.get("title") or "")
        if not title.strip():
            errors.append({"path": "params.title", "message": "title is required"})
        style = params.get("style", "cinematic")
        if style not in post_recipes.TITLE_CARD_STYLES:
            errors.append(
                {"path": "params.style", "message": f"style must be one of {', '.join(post_recipes.TITLE_CARD_STYLES)}"}
            )
        dur = float(params.get("duration_s", 2.5))
        if dur < post_recipes.MIN_CARD_DURATION_S:
            errors.append(
                {
                    "path": "params.duration_s",
                    "message": f"duration_s must be at least {post_recipes.MIN_CARD_DURATION_S}",
                }
            )
        if not errors:
            try:
                post_recipes.layout_title_card_text(
                    title,
                    str(params.get("subtitle") or ""),
                    width=int(params.get("width", 1920)),
                    height=int(params.get("height", 1080)),
                    style=str(style),  # type: ignore[arg-type]
                )
            except ValueError as exc:
                errors.append({"path": "params.title", "message": str(exc)})
        if errors:
            raise ToolInputError(errors)

    def validate(self, inputs: dict[str, Path], params: dict[str, Any]) -> None:
        _ = inputs
        self.validate_params(params)

    def run(self, inputs: dict[str, Path], params: dict[str, Any], out_dir: Path) -> ToolOutput:
        self.validate(inputs, params)
        out_dir.mkdir(parents=True, exist_ok=True)
        out = post_recipes.create_title_card_recipe(
            str(params["title"]),
            out_dir / "title_card.mp4",
            subtitle=str(params.get("subtitle") or ""),
            duration_s=float(params.get("duration_s", 2.5)),
            style=str(params.get("style", "cinematic")),  # type: ignore[arg-type]
            width=int(params.get("width", 1920)),
            height=int(params.get("height", 1080)),
        )
        return ToolOutput(files=[out], data={"output": out.name})


class PostLowerThirdTool(Tool):
    name = "post-lower-third"
    category = "video"
    summary = "Generate a styled lower-third nameplate MP4 clip."
    inputs: dict[str, str] = {}
    params_schema = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "minLength": 1, "maxLength": 120},
            "subtitle": {"type": "string", "maxLength": 160, "default": ""},
            "duration_s": {
                "type": "number",
                "minimum": post_recipes.MIN_CARD_DURATION_S,
                "maximum": 15.0,
                "default": 3.0,
            },
            "style": {"type": "string", "enum": list(post_recipes.LOWER_THIRD_RECIPE_STYLES), "default": "modern"},
            "width": {"type": "integer", "minimum": 160, "maximum": 3840, "default": 1920},
            "height": {"type": "integer", "minimum": 160, "maximum": 3840, "default": 1080},
        },
        "required": ["name"],
    }
    license = "LGPL-2.1-or-later"

    def validate(self, inputs: dict[str, Path], params: dict[str, Any]) -> None:
        _ = inputs
        errors: list[dict[str, str]] = []
        if not str(params.get("name") or "").strip():
            errors.append({"path": "params.name", "message": "name is required"})
        style = params.get("style", "modern")
        if style not in post_recipes.LOWER_THIRD_RECIPE_STYLES:
            errors.append(
                {
                    "path": "params.style",
                    "message": f"style must be one of {', '.join(post_recipes.LOWER_THIRD_RECIPE_STYLES)}",
                }
            )
        dur = float(params.get("duration_s", 3.0))
        if dur < post_recipes.MIN_CARD_DURATION_S:
            errors.append(
                {
                    "path": "params.duration_s",
                    "message": f"duration_s must be at least {post_recipes.MIN_CARD_DURATION_S}",
                }
            )
        if errors:
            raise ToolInputError(errors)

    def run(self, inputs: dict[str, Path], params: dict[str, Any], out_dir: Path) -> ToolOutput:
        self.validate(inputs, params)
        out_dir.mkdir(parents=True, exist_ok=True)
        out = post_recipes.create_lower_third_recipe(
            str(params["name"]),
            out_dir / "lower_third.mp4",
            subtitle=str(params.get("subtitle") or ""),
            duration_s=float(params.get("duration_s", 3.0)),
            style=str(params.get("style", "modern")),  # type: ignore[arg-type]
            width=int(params.get("width", 1920)),
            height=int(params.get("height", 1080)),
        )
        return ToolOutput(files=[out], data={"output": out.name})


class PostSoundscapeTool(Tool):
    name = "post-soundscape"
    category = "audio"
    summary = "Synthesize a procedural ambient, dark, or upbeat stereo WAV soundscape."
    inputs: dict[str, str] = {}
    params_schema = {
        "type": "object",
        "properties": {
            "mood": {"type": "string", "enum": ["ambient", "dark", "upbeat"], "default": "ambient"},
            "duration_s": {"type": "number", "minimum": 0.5, "maximum": 120.0, "default": 10.0},
        },
    }
    license = "MIT"

    def validate(self, inputs: dict[str, Path], params: dict[str, Any]) -> None:
        _ = inputs
        errors: list[dict[str, str]] = []
        mood = params.get("mood", "ambient")
        if mood not in ("ambient", "dark", "upbeat"):
            errors.append({"path": "params.mood", "message": "mood must be 'ambient', 'dark', or 'upbeat'"})
        if errors:
            raise ToolInputError(errors)

    def run(self, inputs: dict[str, Path], params: dict[str, Any], out_dir: Path) -> ToolOutput:
        self.validate(inputs, params)
        out_dir.mkdir(parents=True, exist_ok=True)
        mood = str(params.get("mood", "ambient"))
        out = post_recipes.create_soundscape_recipe(
            out_dir / f"soundscape_{mood}.wav",
            duration_s=float(params.get("duration_s", 10.0)),
            mood=mood,  # type: ignore[arg-type]
        )
        return ToolOutput(files=[out], data={"mood": mood, "output": out.name})


class AudioSpectrogramTool(Tool):
    name = "audio-spectrogram"
    category = "audio"
    summary = "Export a frequency-over-time spectrogram PNG from an audio or video stream."
    inputs = {"audio": "audio/*"}
    params_schema = {
        "type": "object",
        "properties": {
            "width": {"type": "integer", "minimum": 128, "maximum": 4096, "default": 1200},
            "height": {"type": "integer", "minimum": 128, "maximum": 4096, "default": 400},
            "color": {"type": "string", "enum": list(audio_polish.SPECTROGRAM_COLORS), "default": "intensity"},
            "scale": {"type": "string", "enum": list(audio_polish.SPECTROGRAM_SCALES), "default": "log"},
            "legend": {"type": "boolean", "default": True},
        },
    }
    license = "LGPL-2.1-or-later"

    def validate(self, inputs: dict[str, Path], params: dict[str, Any]) -> None:
        errors: list[dict[str, str]] = []
        if "audio" not in inputs or not inputs["audio"].is_file():
            errors.append({"path": "inputs.audio", "message": "input audio file is required"})
        color = params.get("color", "intensity")
        if color not in audio_polish.SPECTROGRAM_COLORS:
            errors.append({"path": "params.color", "message": f"unsupported color {color!r}"})
        scale = params.get("scale", "log")
        if scale not in audio_polish.SPECTROGRAM_SCALES:
            errors.append({"path": "params.scale", "message": f"unsupported scale {scale!r}"})
        if errors:
            raise ToolInputError(errors)

    def run(self, inputs: dict[str, Path], params: dict[str, Any], out_dir: Path) -> ToolOutput:
        self.validate(inputs, params)
        out_dir.mkdir(parents=True, exist_ok=True)
        res = audio_polish.generate_spectrogram(
            inputs["audio"],
            out_dir / "spectrogram.png",
            width=int(params.get("width", 1200)),
            height=int(params.get("height", 400)),
            color=str(params.get("color", "intensity")),
            scale=str(params.get("scale", "log")),
            legend=bool(params.get("legend", True)),
        )
        return ToolOutput(
            files=[res.output_path],
            data={
                "width": res.width,
                "height": res.height,
                "color": res.color,
                "scale": res.scale,
                "sha256": res.sha256,
                "bytes": res.bytes_written,
            },
        )


__all__ = [
    "AudioSpectrogramTool",
    "PostLowerThirdTool",
    "PostRecipeTool",
    "PostSoundscapeTool",
    "PostSplitScreenTool",
    "PostTitleCardTool",
    "PostTransitionTool",
]
