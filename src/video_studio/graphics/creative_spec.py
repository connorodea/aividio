"""Trusted declarative creative adapter to the existing graphics SceneSpec.

No user-provided markup, script, file path or URL crosses this boundary. This
first slice supports text, rectangles and content-pinned raster images. Only
trusted, already tenant-authorized bytes may be supplied by the job adapter.
Video and audio asset binding remain outside this compiler.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
from collections.abc import Mapping
from importlib.resources import files
from typing import Annotated, Literal

from PIL import Image
from pydantic import BaseModel, ConfigDict, Field, model_validator

from video_studio.graphics.scene import (
    MAX_DURATION_S,
    MAX_FPS,
    MAX_HEIGHT,
    MAX_WIDTH,
    SceneSpec,
)
from video_studio.raster_asset import MAX_IMAGE_SOURCE_BYTES, canonical_png

MAX_LAYERS = 64
MAX_KEYFRAMES = 64
MAX_TEXT = 2048
MAX_SPEC_BYTES = 128 * 1024
MAX_IMAGE_ASSETS = 8
MAX_TOTAL_IMAGE_SOURCE_BYTES = 1024 * 1024
MAX_TOTAL_EMBEDDED_PNG_BYTES = 512 * 1024
# Bound the entire generated HTML separately from the unbound composition.
MAX_BOUND_JSON_BYTES = 768 * 1024
# One pinned bundled font fits within SceneSpec's unchanged one-million-character
# HTML ceiling. Font-bearing scenes share this budget with their raster images.
MAX_FONT_BOUND_JSON_BYTES = 990_000
FONT_SHA256 = "e6476c1b80502924294eed40894c5b18e06c181444ca953e5334262df9c27724"
FontId = Literal["sans-serif", "dejavu-sans-bold-v1"]
# Initial internal admission ceiling; not a subscription limit.
MAX_PIXEL_FRAMES = 2_000_000_000

Identifier = Annotated[str, Field(strict=True, pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")]
Color = Annotated[str, Field(strict=True, pattern=r"^#[0-9a-fA-F]{6}([0-9a-fA-F]{2})?$")]
Text = Annotated[str, Field(strict=True, max_length=MAX_TEXT)]
Frame = Annotated[int, Field(strict=True, ge=0)]
AssetId = Annotated[str, Field(strict=True, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")]
Sha256 = Annotated[str, Field(strict=True, pattern=r"^[a-f0-9]{64}$")]


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class Keyframe(_StrictModel):
    """Full transform at a layer-relative frame; easing applies to the next segment."""

    frame: Frame
    x: float = Field(default=0, strict=True, ge=-8192, le=8192)
    y: float = Field(default=0, strict=True, ge=-8192, le=8192)
    scale: float = Field(default=1, strict=True, gt=0, le=16)
    rotation: float = Field(default=0, strict=True, ge=-3600, le=3600)
    opacity: float = Field(default=1, strict=True, ge=0, le=1)
    easing: Literal["linear", "hold", "ease_in", "ease_out", "ease_in_out"] = "linear"


class _Layer(_StrictModel):
    id: Identifier
    start_frame: Frame = 0
    end_frame: Frame
    width: int = Field(strict=True, ge=1, le=MAX_WIDTH)
    height: int = Field(strict=True, ge=1, le=MAX_HEIGHT)
    keyframes: tuple[Keyframe, ...] = Field(default=(Keyframe(frame=0),), min_length=1, max_length=MAX_KEYFRAMES)

    @model_validator(mode="after")
    def _check_timing(self) -> _Layer:
        duration = self.end_frame - self.start_frame
        if duration <= 0:
            raise ValueError("layer interval must be nonempty")
        frames = [key.frame for key in self.keyframes]
        if frames[0] != 0 or frames != sorted(set(frames)) or frames[-1] >= duration:
            raise ValueError("keyframes must start at zero, increase strictly and stay within the layer")
        return self


class RectangleLayer(_Layer):
    kind: Literal["rectangle"]
    color: Color


class TextLayer(_Layer):
    kind: Literal["text"]
    color: Color = "#FFFFFF"
    font_size: int = Field(default=32, strict=True, ge=1, le=512)
    font_id: FontId = "sans-serif"
    text: Text | None = None
    variable: Identifier | None = None

    @model_validator(mode="after")
    def _check_text(self) -> TextLayer:
        if (self.text is None) == (self.variable is None):
            raise ValueError("set exactly one of text or variable")
        return self


class RasterLayer(_Layer):
    """An immutable reference, never a caller-supplied URL or filesystem path."""

    asset_id: AssetId
    asset_sha256: Sha256


class ImageLayer(RasterLayer):
    kind: Literal["image"]
    fit: Literal["contain", "cover", "fill"] = "contain"


class PixelMagnifier(RasterLayer):
    """Verified Three.js camera move over an 8 by 8 crop of a pinned workspace image."""

    kind: Literal["pixel_magnifier_v1"]
    origin: tuple[Frame, Frame]
    focus: tuple[Annotated[int, Field(strict=True, ge=0, le=7)], Annotated[int, Field(strict=True, ge=0, le=7)]]


Layer = Annotated[RectangleLayer | TextLayer | ImageLayer | PixelMagnifier, Field(discriminator="kind")]


class CreativeSpec(_StrictModel):
    """Authoring contract; SceneSpec remains the existing graphics render input.

    Frames are zero-based. Layer visibility is [start_frame, end_frame).
    Layer order is back-to-front. Static images select a single frame.
    """

    version: Literal["1"] = "1"
    width: int = Field(strict=True, ge=2, le=MAX_WIDTH)
    height: int = Field(strict=True, ge=2, le=MAX_HEIGHT)
    fps: int = Field(default=30, strict=True, ge=1, le=MAX_FPS)
    frame_count: int = Field(strict=True, ge=1, le=int(MAX_DURATION_S * MAX_FPS))
    background: Color = "#000000"
    layers: tuple[Layer, ...] = Field(min_length=1, max_length=MAX_LAYERS)

    @model_validator(mode="after")
    def _check_composition(self) -> CreativeSpec:
        if self.width % 2 or self.height % 2:
            raise ValueError("canvas dimensions must be even")
        if self.frame_count > self.fps * MAX_DURATION_S:
            raise ValueError("composition exceeds maximum duration")
        if self.width * self.height * self.frame_count > MAX_PIXEL_FRAMES:
            raise ValueError("composition exceeds pixel-frame budget")
        if len({layer.id for layer in self.layers}) != len(self.layers):
            raise ValueError("duplicate layer id")
        if any(layer.end_frame > self.frame_count for layer in self.layers):
            raise ValueError("layer ends after composition")
        magnifiers = [layer for layer in self.layers if isinstance(layer, PixelMagnifier)]
        if len(magnifiers) > 1 or any(layer.width * layer.height > self.width * self.height for layer in magnifiers):
            raise ValueError("use at most one magnifier within the canvas pixel budget")
        image_refs(self)
        if len(self.model_dump_json().encode("utf-8")) > MAX_SPEC_BYTES:
            raise ValueError("composition exceeds encoded size budget")
        return self


def image_refs(spec: CreativeSpec) -> dict[str, str]:
    refs: dict[str, str] = {}
    for layer in spec.layers:
        if isinstance(layer, RasterLayer):
            prior = refs.setdefault(layer.asset_id, layer.asset_sha256)
            if prior != layer.asset_sha256:
                raise ValueError("conflicting digests for one image asset")
    if len(refs) > MAX_IMAGE_ASSETS:
        raise ValueError("composition exceeds image asset count budget")
    return refs


def _bind_images(spec: CreativeSpec, resolved_images: Mapping[str, bytes] | None) -> dict[str, bytes]:
    refs = image_refs(spec)
    supplied = {} if resolved_images is None else dict(resolved_images)
    if set(supplied) != set(refs):
        raise ValueError("resolved images must match referenced asset ids exactly")
    total_source = 0
    for asset_id, source in supplied.items():
        if type(source) is not bytes or not 0 < len(source) <= MAX_IMAGE_SOURCE_BYTES:
            raise ValueError("resolved image must be bounded bytes")
        total_source += len(source)
        if total_source > MAX_TOTAL_IMAGE_SOURCE_BYTES:
            raise ValueError("composition exceeds total source image budget")
        if hashlib.sha256(source).hexdigest() != refs[asset_id]:
            raise ValueError("image content digest mismatch")
    total_png = 0
    result: dict[str, bytes] = {}
    for asset_id in sorted(refs):
        png = canonical_png(supplied[asset_id])
        total_png += len(png)
        if total_png > MAX_TOTAL_EMBEDDED_PNG_BYTES:
            raise ValueError("composition exceeds embedded PNG budget")
        result[asset_id] = png
    return result


def _bind_fonts(spec: CreativeSpec) -> dict[str, str]:
    """Embed only the existing licensed, hash-pinned package font; never a path or URL."""
    if not any(isinstance(layer, TextLayer) and layer.font_id == "dejavu-sans-bold-v1" for layer in spec.layers):
        return {}
    resource = files("video_studio").joinpath("assets/fonts/DejaVuSans-Bold.ttf")
    try:
        with resource.open("rb") as source:
            payload = source.read(705_685)
    except OSError as exc:
        raise ValueError("bundled creative font is unavailable") from exc
    if len(payload) != 705_684 or hashlib.sha256(payload).hexdigest() != FONT_SHA256:
        raise ValueError("bundled creative font content digest mismatch")
    return {"dejavu-sans-bold-v1": "data:font/ttf;base64," + base64.b64encode(payload).decode("ascii")}


# Application-owned script. All caller data is read from an inert JSON element,
# assigned through DOM properties, and never passed to HTML or code evaluation.
_DOCUMENT_START = """<!doctype html><html><head><meta charset="utf-8">
<style>
html,body{margin:0;padding:0;overflow:hidden}
#stage{position:relative;overflow:hidden}
.layer{position:absolute;left:0;top:0;transform-origin:0 0;overflow:hidden;
white-space:pre-wrap;overflow-wrap:anywhere;box-sizing:border-box;font-family:sans-serif}
</style></head><body><div id="stage"></div>
<script id="creative-data" type="application/json">"""

_DOCUMENT_END = """
</script><script>
(() => {
  const data = JSON.parse(document.getElementById("creative-data").textContent);
  const stage = document.getElementById("stage");
  stage.style.width = data.width + "px";
  stage.style.height = data.height + "px";
  stage.style.backgroundColor = data.background;
  const images = [];
  const magnifiers = new Map();
  const nodes = data.layers.map(layer => {
    const node = document.createElement("div");
    node.className = "layer";
    node.style.width = layer.width + "px";
    node.style.height = layer.height + "px";
    if (layer.kind === "rectangle") {
      node.style.backgroundColor = layer.color;
    } else if (layer.kind === "pixel_magnifier_v1") {
      magnifiers.set(node, createPixelMagnifier(node, layer.pixels, layer.focus, layer.width, layer.height));
    } else if (layer.kind === "image") {
      const image = document.createElement("img");
      image.alt = "";
      image.style.width = "100%";
      image.style.height = "100%";
      image.style.display = "block";
      image.style.objectFit = layer.fit;
      image.src = data.images[layer.asset_id];
      node.appendChild(image);
      images.push(image);
    } else {
      node.style.color = layer.color;
      node.style.fontSize = layer.font_size + "px";
      node.style.fontFamily = layer.font_id;
      node.textContent = layer.text;
    }
    stage.appendChild(node);
    return node;
  });

  function ease(kind, t) {
    if (kind === "hold") return 0;
    if (kind === "ease_in") return t * t;
    if (kind === "ease_out") return 1 - (1 - t) * (1 - t);
    if (kind === "ease_in_out") return t < 0.5 ? 2 * t * t : 1 - 2 * (1 - t) * (1 - t);
    return t;
  }

  function state(keys, frame) {
    let index = 0;
    while (index + 1 < keys.length && keys[index + 1].frame <= frame) index += 1;
    const a = keys[index], b = keys[index + 1];
    if (!b) return a;
    const t = ease(a.easing, (frame - a.frame) / (b.frame - a.frame));
    const result = {};
    for (const k of ["x", "y", "scale", "rotation", "opacity"]) {
      result[k] = a[k] + (b[k] - a[k]) * t;
    }
    return result;
  }

  function paint(frame) {
    data.layers.forEach((layer, i) => {
      const node = nodes[i];
      const visible = layer.start_frame <= frame && frame < layer.end_frame;
      node.style.display = visible ? "block" : "none";
      if (!visible) return;
      const localFrame = frame - layer.start_frame;
      if (magnifiers.has(node)) magnifiers.get(node)(localFrame / data.fps);
      const s = state(layer.keyframes, localFrame);
      node.style.opacity = String(s.opacity);
      node.style.transform = "translate(" + s.x + "px," + s.y + "px) rotate(" +
        s.rotation + "deg) scale(" + s.scale + ")";
    });
  }

  const selectedFrames = data.frame_ranges?.flatMap(([start, end]) =>
    Array.from({length: end - start + 1}, (_, index) => start + index));
  const sourceFrame = index => data.still_frame ??
    (selectedFrames === undefined ? index : selectedFrames[index]);

  let decoded;
  window.__vsSeek = async t => {
    decoded ??= Promise.all([
      ...images.map(image => image.decode()),
      ...Object.entries(data.fonts).map(async ([id, source]) => {
        const font = new FontFace(id, "url(" + source + ")");
        await font.load();
        document.fonts.add(font);
      }),
    ]);
    await decoded;
    paint(sourceFrame(Math.round(t * data.fps)));
  };
  paint(sourceFrame(0));
})();
</script></body></html>"""


def _selected_frame_count(frame_ranges: tuple[tuple[int, int], ...], source_count: int) -> int:
    if not frame_ranges:
        raise ValueError("frame selection must include at least one frame")
    previous_end = -1
    count = 0
    for start, end in frame_ranges:
        if type(start) is not int or type(end) is not int or not 0 <= start <= end < source_count:
            raise ValueError("frame range is reversed or outside the composition")
        if start <= previous_end:
            raise ValueError("frame ranges must be in ascending order with no overlap")
        previous_end = end
        count += end - start + 1
    return count


def compile_scene(
    spec: CreativeSpec,
    variables: Mapping[str, str] | None = None,
    *,
    still_frame: int | None = None,
    frame_ranges: tuple[tuple[int, int], ...] | None = None,
    resolved_images: Mapping[str, bytes] | None = None,
    transparent: bool = False,
    transparent_motion: bool = False,
) -> SceneSpec:
    """Bind variables and previously authorized images to the existing SceneSpec.

    The caller must perform tenant authorization before supplying resolved_images.
    The compiler verifies content hashes and safe raster formats, not ownership.
    No files are written. For PNG alpha, choose a still_frame and transparent=True
    with an alpha-bearing background; the default opaque capture composites onto
    the browser's white background. JPEG output must use the opaque capture.
    Motion frame ranges are inclusive and use the original composition clock.
    Trusted motion workers may instead choose transparent_motion=True and render
    the full scene to ProRes 4444 MOV. The authored stage background is preserved;
    use an alpha-bearing background for an overlay. This is not a public input.
    """
    expected = {layer.variable for layer in spec.layers if isinstance(layer, TextLayer) and layer.variable is not None}
    supplied = {} if variables is None else dict(variables)
    if set(supplied) != expected:
        raise ValueError("variables must match the declared text slots exactly")
    if any(type(value) is not str or len(value) > MAX_TEXT for value in supplied.values()):
        raise ValueError("each text variable must be a bounded string")
    if still_frame is not None and (type(still_frame) is not int or not 0 <= still_frame < spec.frame_count):
        raise ValueError("still_frame is outside the composition")

    frame_count = 1 if still_frame is not None else spec.frame_count
    if frame_ranges is not None:
        if still_frame is not None:
            raise ValueError("frame ranges and still_frame are mutually exclusive")
        frame_count = _selected_frame_count(frame_ranges, spec.frame_count)

    if type(transparent) is not bool or (transparent and still_frame is None):
        raise ValueError("transparent creative capture requires a selected still frame")

    if type(transparent_motion) is not bool or (
        transparent_motion and (still_frame is not None or frame_ranges is not None or transparent)
    ):
        raise ValueError("transparent motion requires the full composition without still capture")

    data = spec.model_dump(mode="json")
    for layer in data["layers"]:
        if layer["kind"] == "text":
            variable = layer.pop("variable")
            if variable is not None:
                layer["text"] = supplied[variable]
    data["still_frame"] = still_frame
    if frame_ranges is not None:
        data["frame_ranges"] = frame_ranges
    # Escape ALL '<' characters, including mixed-case closing script tags.
    encoded = json.dumps(data, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)
    encoded = encoded.replace("<", "\\u003c")
    if len(encoded.encode("utf-8")) > MAX_SPEC_BYTES:
        raise ValueError("bound composition exceeds encoded size budget")

    images = _bind_images(spec, resolved_images)
    resources = ""
    for layer in data["layers"]:
        if layer["kind"] == "pixel_magnifier_v1":
            x, y = layer["origin"]
            with Image.open(io.BytesIO(images[layer["asset_id"]])) as image:
                if x + 8 > image.width or y + 8 > image.height:
                    raise ValueError("the entire magnifier crop must fit inside the source image")
                crop = image.crop((x, y, x + 8, y + 8)).convert("RGBA")
                # Match the opaque Three.js scene backdrop, including semi-transparent source pixels.
                backdrop = Image.new("RGBA", crop.size, (20, 24, 30, 255))
                pixels = Image.alpha_composite(backdrop, crop).convert("RGB")
                layer["pixels"] = list(pixels.tobytes())
            graphics = files("video_studio.graphics")
            vendor = graphics.joinpath("vendor", "three.min.js").read_text("utf-8")
            recipe = graphics.joinpath("templates", "pixel_magnifier_v1.js").read_text("utf-8")
            resources = f"<script>{vendor}</script><script>{recipe}</script>"
    plain_images = {layer.asset_id for layer in spec.layers if isinstance(layer, ImageLayer)}
    data["images"] = {
        key: "data:image/png;base64," + base64.b64encode(images[key]).decode("ascii") for key in plain_images
    }
    data["fonts"] = _bind_fonts(spec)
    encoded = json.dumps(data, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)
    encoded = encoded.replace("<", "\\u003c")
    bound_limit = MAX_FONT_BOUND_JSON_BYTES if data["fonts"] else MAX_BOUND_JSON_BYTES
    if len(encoded.encode("utf-8")) > bound_limit:
        raise ValueError("bound composition exceeds total embedded data budget")

    return SceneSpec(
        html=_DOCUMENT_START.replace("</head>", resources + "</head>") + encoded + _DOCUMENT_END,
        width=spec.width,
        height=spec.height,
        fps=spec.fps,
        duration_s=frame_count / spec.fps,
        transparent=transparent or transparent_motion,
    )
