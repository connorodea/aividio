"""Built-in animation style catalog for code-drawn films rendered via `video_studio.graphics.render`.

Each style carries an original concise description, a five-color palette, and structured render hints used by
the film `SceneSpec` builder and style-bible adapter. All styles render directly through the sandboxed Chromium
graphics runtime (`graphics.render.render_scene`).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class AnimationStyle:
    """One built-in visual style for code-drawn animated films."""

    id: str
    name: str
    description: str
    palette: tuple[str, str, str, str, str]  # bg, surface, primary, accent, ink
    render_hints: dict[str, Any]


STYLE_CATALOG: tuple[AnimationStyle, ...] = (
    AnimationStyle(
        id="pixel_art",
        name="Pixel Art",
        description="Crisp low-resolution sprite graphics with stepped motion and retro arcade palettes.",
        palette=("#10141f", "#1e2740", "#4cc9f0", "#f72585", "#f8f9fa"),
        render_hints={
            "pixel_scale": 6,
            "dither": True,
            "stroke_px": 0,
            "frame_step": 2,
            "lighting": "pixel_halo",
            "background_pattern": "pixel_grid",
        },
    ),
    AnimationStyle(
        id="paper_cutout",
        name="Paper Cut-Out",
        description="Layered cardstock silhouettes with soft drop shadows and tactile matte grain.",
        palette=("#221f1d", "#f4ece1", "#e07a5f", "#f2cc8f", "#2b2d42"),
        render_hints={
            "shadow_offset_px": 8,
            "paper_grain": 0.14,
            "stroke_px": 2,
            "frame_step": 2,
            "lighting": "soft_overhead",
            "background_pattern": "layered_hills",
        },
    ),
    AnimationStyle(
        id="ink_wash",
        name="Ink Wash",
        description="Expressive monochrome brush strokes bleeding across warm rice-paper tones with a single accent.",
        palette=("#f3efe6", "#e6dfd1", "#1f2421", "#b5382a", "#141615"),
        render_hints={
            "brush_bleed": True,
            "paper_grain": 0.18,
            "stroke_px": 4,
            "frame_step": 2,
            "lighting": "wash_vignette",
            "background_pattern": "wash_mist",
        },
    ),
    AnimationStyle(
        id="rubber_hose_1930s",
        name="1930s Rubber Hose",
        description="Vintage pie-eyed cartoon bounce in sepia monochrome with playful film flicker.",
        palette=("#1c1915", "#e8dec8", "#2d261e", "#d4a373", "#f6f0e2"),
        render_hints={
            "film_grain": 0.22,
            "vignette": 0.45,
            "stroke_px": 5,
            "frame_step": 2,
            "lighting": "vintage_flicker",
            "background_pattern": "stage_curtain",
        },
    ),
    AnimationStyle(
        id="clay_3d",
        name="3D Clay",
        description="Sculpted matte clay forms with warm rim lighting and gentle stop-motion cadence.",
        palette=("#1c1b29", "#34314c", "#ff8c69", "#ffd166", "#fff8f0"),
        render_hints={
            "soft_shading": True,
            "rim_highlight": True,
            "stroke_px": 0,
            "frame_step": 2,
            "lighting": "studio_softbox",
            "background_pattern": "diorama_stage",
        },
    ),
    AnimationStyle(
        id="stained_glass",
        name="Stained Glass",
        description="Jewel-toned translucent facets framed in thick dark leadwork with backlit glow.",
        palette=("#0b0d17", "#1a2238", "#e63946", "#ffb703", "#f1faee"),
        render_hints={
            "lead_width_px": 5,
            "facet_overlay": True,
            "stroke_px": 5,
            "frame_step": 1,
            "lighting": "backlit_bloom",
            "background_pattern": "stained_mosaic",
        },
    ),
    AnimationStyle(
        id="woodcut",
        name="Woodcut Print",
        description="High-contrast carved relief silhouettes with diagonal hatching and parchment tone.",
        palette=("#f0e6d2", "#dfd0b4", "#1b1917", "#8f2d21", "#141210"),
        render_hints={
            "hatch_lines": True,
            "paper_grain": 0.2,
            "stroke_px": 4,
            "frame_step": 2,
            "lighting": "stark_relief",
            "background_pattern": "woodcut_hatch",
        },
    ),
    AnimationStyle(
        id="chalkboard",
        name="Chalkboard",
        description="Hand-drawn powdery chalk strokes over a dusty dark slate classroom board.",
        palette=("#16231e", "#1e3029", "#eef5db", "#ffd166", "#f8f9fa"),
        render_hints={
            "chalk_dust": 0.18,
            "wobble_px": 2,
            "stroke_px": 3,
            "frame_step": 2,
            "lighting": "matte_slate",
            "background_pattern": "chalk_smudge",
        },
    ),
    AnimationStyle(
        id="comic_panels",
        name="Comic Panels",
        description="Bold ink outlines, Ben-Day halftone shading, gutter borders, and punchy action bursts.",
        palette=("#f8f5ec", "#fffdf7", "#0077b6", "#ffbe0b", "#111111"),
        render_hints={
            "halftone": True,
            "panel_gutters": True,
            "stroke_px": 5,
            "frame_step": 1,
            "lighting": "graphic_flat",
            "background_pattern": "comic_halftone",
        },
    ),
    AnimationStyle(
        id="shadow_puppets",
        name="Shadow Puppets",
        description="Articulated pitch-black silhouettes backlit against a warm amber lantern screen.",
        palette=("#261207", "#f29f3d", "#0b090a", "#ffd166", "#fff3d6"),
        render_hints={
            "silhouette_only": True,
            "vignette": 0.5,
            "stroke_px": 2,
            "frame_step": 1,
            "lighting": "amber_backlight",
            "background_pattern": "lantern_glow",
        },
    ),
    AnimationStyle(
        id="blueprint",
        name="Blueprint",
        description="Technical drafting lines, callout ticks, and crisp white geometry on Prussian blue grid paper.",
        palette=("#0d2b52", "#143d73", "#d8ecff", "#4cc9f0", "#ffffff"),
        render_hints={
            "grid_spacing_px": 48,
            "wobble_px": 0,
            "stroke_px": 2,
            "frame_step": 1,
            "lighting": "drafting_crisp",
            "background_pattern": "blueprint_grid",
        },
    ),
    AnimationStyle(
        id="newspaper_collage",
        name="Newspaper Collage",
        description="Torn newsprint textures, stark editorial headlines, and cut-paste zine compositions.",
        palette=("#e5dfd3", "#d4cbb8", "#1d1d1b", "#d62828", "#141413"),
        render_hints={
            "paper_grain": 0.25,
            "torn_edges": True,
            "stroke_px": 3,
            "frame_step": 2,
            "lighting": "newsprint_flat",
            "background_pattern": "newsprint_columns",
        },
    ),
    AnimationStyle(
        id="watercolour",
        name="Watercolour",
        description="Translucent pigment washes with soft feathered edges over cold-press paper.",
        palette=("#f6f2ea", "#e8eef2", "#457b9d", "#e76f51", "#264653"),
        render_hints={
            "soft_bloom": True,
            "paper_grain": 0.16,
            "stroke_px": 2,
            "frame_step": 2,
            "lighting": "diffuse_daylight",
            "background_pattern": "watercolour_wash",
        },
    ),
    AnimationStyle(
        id="retro_anime",
        name="Retro Anime",
        description="Late-80s cel-shaded twilight horizons, subtle chromatic bloom, and kinetic speed lines.",
        palette=("#120d26", "#25184d", "#ff6b9d", "#48cae4", "#fff5fb"),
        render_hints={
            "cel_shading": True,
            "scanlines": True,
            "stroke_px": 3,
            "frame_step": 1,
            "lighting": "twilight_glow",
            "background_pattern": "retro_skyline",
        },
    ),
    AnimationStyle(
        id="neon_line_art",
        name="Neon Line Art",
        description="Luminous electric vector contours floating over deep obsidian darkness with soft bloom.",
        palette=("#06070d", "#0e1221", "#00f5d4", "#ff007f", "#f0f7ff"),
        render_hints={
            "neon_glow": True,
            "stroke_px": 3,
            "frame_step": 1,
            "lighting": "emissive_bloom",
            "background_pattern": "dark_horizon",
        },
    ),
    AnimationStyle(
        id="isometric",
        name="Isometric",
        description="Clean 30-degree axonometric dioramas with crisp directional planes and geometric clarity.",
        palette=("#161b26", "#232b3e", "#38bdf8", "#fb7185", "#f8fafc"),
        render_hints={
            "iso_grid": True,
            "stroke_px": 2,
            "frame_step": 1,
            "lighting": "three_plane_shaded",
            "background_pattern": "isometric_grid",
        },
    ),
    AnimationStyle(
        id="low_poly",
        name="Low Poly",
        description="Faceted triangular meshes with flat-shaded color gradients and crisp geometric light.",
        palette=("#0f172a", "#1e293b", "#6366f1", "#f59e0b", "#f8fafc"),
        render_hints={
            "faceted_mesh": True,
            "stroke_px": 1,
            "frame_step": 1,
            "lighting": "flat_facet",
            "background_pattern": "poly_triangles",
        },
    ),
    AnimationStyle(
        id="memphis",
        name="Memphis",
        description="Playful 1980s postmodern confetti of bold primaries, squiggles, and polka-dot geometry.",
        palette=("#fff5e4", "#ffe4c4", "#ff595e", "#1982c4", "#1b1b1e"),
        render_hints={
            "confetti_shapes": True,
            "stroke_px": 4,
            "frame_step": 1,
            "lighting": "pop_flat",
            "background_pattern": "memphis_pattern",
        },
    ),
    AnimationStyle(
        id="line_art",
        name="Line Art",
        description="Minimalist single-weight ink illustration on clean paper with sparse accent highlights.",
        palette=("#faf8f5", "#efebe3", "#1a1a1a", "#e63946", "#111111"),
        render_hints={
            "wobble_px": 1,
            "stroke_px": 3,
            "frame_step": 1,
            "lighting": "clean_paper",
            "background_pattern": "minimal_floor",
        },
    ),
    AnimationStyle(
        id="flat_design",
        name="Flat Design",
        description="Clean vector shapes, balanced negative space, and modern editorial color blocking.",
        palette=("#11131a", "#1b1f2b", "#4ea8de", "#ff5d8f", "#f8f9fa"),
        render_hints={
            "stroke_px": 0,
            "frame_step": 1,
            "lighting": "soft_glow",
            "background_pattern": "minimal_floor",
        },
    ),
    AnimationStyle(
        id="felt",
        name="Felt & Fabric",
        description="Warm stitched wool-felt appliques with dashed seam outlines and cozy handmade grain.",
        palette=("#262220", "#3a3330", "#e76f51", "#e9c46a", "#faf3e0"),
        render_hints={
            "stitch_outline": True,
            "paper_grain": 0.22,
            "stroke_px": 3,
            "frame_step": 2,
            "lighting": "warm_lamp",
            "background_pattern": "fabric_weave",
        },
    ),
    AnimationStyle(
        id="origami",
        name="Origami",
        description="Creased folded-paper forms with crisp diagonal shadow planes and delicate studio lighting.",
        palette=("#e8edf2", "#d8e2ec", "#3a86ff", "#ff006e", "#1d3557"),
        render_hints={
            "fold_creases": True,
            "stroke_px": 1,
            "frame_step": 1,
            "lighting": "directional_fold",
            "background_pattern": "folded_facets",
        },
    ),
    AnimationStyle(
        id="glassmorphism",
        name="Glassmorphism",
        description="Frosted translucent panes, soft aurora colour blobs, and crisp specular rim highlights.",
        palette=("#0b0f1e", "#161d36", "#72efdd", "#b5179e", "#f8f9fa"),
        render_hints={
            "frosted_panels": True,
            "specular_border": True,
            "stroke_px": 2,
            "frame_step": 1,
            "lighting": "aurora_glow",
            "background_pattern": "aurora_blobs",
        },
    ),
)

_BY_ID: dict[str, AnimationStyle] = {s.id: s for s in STYLE_CATALOG}

STYLE_ALIASES: dict[str, str] = {
    "pixel": "pixel_art",
    "paper": "paper_cutout",
    "paper-cut-out": "paper_cutout",
    "paper_cut_out": "paper_cutout",
    "ink": "ink_wash",
    "rubber_hose": "rubber_hose_1930s",
    "1930s_rubber_hose": "rubber_hose_1930s",
    "3d_clay": "clay_3d",
    "clay": "clay_3d",
    "woodcut_print": "woodcut",
    "chalk": "chalkboard",
    "chalk_on_blackboard": "chalkboard",
    "comic": "comic_panels",
    "comic_book_panels": "comic_panels",
    "shadow": "shadow_puppets",
    "blueprint_drawings": "blueprint",
    "newspaper": "newspaper_collage",
    "watercolor": "watercolour",
    "anime": "retro_anime",
    "neon": "neon_line_art",
    "felt_and_fabric": "felt",
    "flat": "flat_design",
    "glass": "glassmorphism",
}


def normalize_style_id(raw: str) -> str:
    """Resolve user-supplied style names (hyphens, spaces, common aliases) to a canonical style id."""
    key = raw.strip().lower().replace("-", "_").replace(" ", "_")
    while "__" in key:
        key = key.replace("__", "_")
    if key in _BY_ID:
        return key
    if key in STYLE_ALIASES:
        return STYLE_ALIASES[key]
    raise KeyError(f"unknown animation style {raw!r}; choose from {', '.join(_BY_ID)}")


def get_style(raw: str) -> AnimationStyle:
    return _BY_ID[normalize_style_id(raw)]


def style_to_dict(style: AnimationStyle) -> dict[str, Any]:
    return {
        "id": style.id,
        "name": style.name,
        "description": style.description,
        "palette": {
            "background": style.palette[0],
            "surface": style.palette[1],
            "primary": style.palette[2],
            "accent": style.palette[3],
            "ink": style.palette[4],
        },
        "render_hints": dict(style.render_hints),
        "renderer": "graphics.render",
    }


def list_styles() -> list[dict[str, Any]]:
    return [style_to_dict(s) for s in STYLE_CATALOG]


DEFAULT_STYLE_TEST_STYLES: tuple[str, ...] = (
    "pixel_art",
    "paper_cutout",
    "ink_wash",
    "chalkboard",
    "neon_line_art",
)
