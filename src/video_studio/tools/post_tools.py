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

    def validate(self, inputs: dict[str, Path], params: dict[str, Any]) -> None:
        errors: list[dict[str, str]] = []
        if "video" not in inputs or not inputs["video"].is_file():
            errors.append({"path": "inputs.video", "message": "input video file is required"})
        recipe = params.get("recipe", "cinematic")
        if recipe not in _VIDEO_RECIPES:
            errors.append({"path": "params.recipe", "message": f"choose one of {', '.join(_VIDEO_RECIPES)}"})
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
        # keyframes
        kf = post_recipes.extract_keyframe_report(src, out_dir / "keyframes", count=int(params.get("count", 6)))
        return ToolOutput(files=[Path(f.path) for f in kf.frames], data=kf.to_dict())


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


__all__ = ["AudioSpectrogramTool", "PostRecipeTool"]
