from __future__ import annotations
"""
PIQ Playwright / Headless Browser Graphic Overlay Renderer (Upgraded v2 Compatibility Adapter)

Delegates all browser rendering to `studio_core.SingleOwnerBrowserWorker` so:
1. A single dedicated background thread owns the browser instance (zero cross-thread sync Page sharing!).
2. Works seamlessly with Playwright OR Selenium Headless Chromium when `playwright` Python package is absent.
3. Explicitly awaits `document.fonts.ready` and image decode completion before capture.
4. Enforces readability floors instead of shrinking overflowing text down to 16px indefinitely.
5. Supports fast RGBA PNG static imports alongside legacy ProRes 4444 `.mov` callers.
"""
import ast
from pathlib import Path
from jinja2 import Environment, FileSystemLoader

from studio_core.browser_worker import SingleOwnerBrowserWorker, get_shared_browser_worker
from studio_core.cache_and_jobs import DependencyCache, run_media_subprocess
from studio_core.schemas import sha256_text


class ASTValidator(ast.NodeVisitor):
    def visit_Import(self, node):
        for alias in node.names:
            if "ImageDraw" in alias.name:
                raise RuntimeError("AST BAN VIOLATION: PIL.ImageDraw is prohibited.")
        self.generic_visit(node)

    def visit_ImportFrom(self, node):
        if node.module and "PIL" in node.module:
            for alias in node.names:
                if alias.name == "ImageDraw":
                    raise RuntimeError("AST BAN VIOLATION: PIL.ImageDraw is prohibited.")
        self.generic_visit(node)


def assert_no_imagedraw(file_path: Path):
    source = file_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(file_path))
    ASTValidator().visit(tree)


class PlaywrightRenderer:
    def __init__(self, template_dir: Path, cache_dir: Path | None = None):
        self.template_dir = template_dir
        self.jinja_env = Environment(loader=FileSystemLoader(str(template_dir)))
        self._cache = DependencyCache(cache_dir) if cache_dir else None
        self._worker: SingleOwnerBrowserWorker = get_shared_browser_worker()

    def start(self):
        self._worker.start()

    def close(self):
        # Shared process-level worker remains warm across renders and episodes.
        pass

    def render_template_to_png(self, template_name: str, context: dict, out_png: Path):
        import shutil
        tpl = self.jinja_env.get_template(template_name)
        html_content = tpl.render(**context)
        # Strip external fonts.googleapis.com @import so offline/hermetic builds never stall on network!
        clean_Lines = [ln for ln in html_content.splitlines() if "fonts.googleapis.com" not in ln]
        clean_html = "\n".join(clean_Lines)
        key_mat = {
            "renderer_version": self._worker.RENDERER_VERSION,
            "component_id": f"legacy_tpl:{template_name}",
            "html_sha256": sha256_text(clean_html),
            "width": 1920,
            "height": 1080,
        }
        if self._cache is not None:
            hit = self._cache.lookup("graphics_png", key_mat, ".png", record_stats=True)
            if hit is not None:
                out_png.parent.mkdir(parents=True, exist_ok=True)
                if hit.resolve() != out_png.resolve():
                    shutil.copy2(hit, out_png)
                return
        self._worker.render_html_to_png(
            component_id=f"legacy_tpl:{template_name}",
            html_content=clean_html,
            out_png=out_png,
            width=1920,
            height=1080,
            min_body_px=16,
            min_heading_px=22,
        )
        if self._cache is not None and out_png.exists():
            self._cache.store_artifact(
                "graphics_png",
                key_mat,
                ".png",
                producer_fn=lambda tmp_p: shutil.copy2(out_png, tmp_p),
            )

    def render_to_prores4444(self, template_name: str, context: dict, out_mov: Path, duration_sec: float):
        temp_png = out_mov.with_suffix(".png")
        self.render_template_to_png(template_name, context, temp_png)
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-loop", "1", "-framerate", "30", "-t", f"{duration_sec:.3f}", "-i", str(temp_png),
            "-threads", "0", "-c:v", "prores_ks", "-profile:v", "4444", "-pix_fmt", "yuva444p10le",
            "-r", "30", "-s", "1920x1080",
            str(out_mov),
        ]
        run_media_subprocess(cmd, timeout_sec=120.0, check=True)

    def render_state_sequence_to_prores4444(self, states: list[tuple[str, dict, float]], out_mov: Path):
        segment_movs = []
        concat_txt = out_mov.parent / f"{out_mov.stem}_concat.txt"
        for idx, (tpl_name, ctx, dur) in enumerate(states):
            seg_mov = out_mov.parent / f"{out_mov.stem}_seg{idx}.mov"
            self.render_to_prores4444(tpl_name, ctx, seg_mov, dur)
            segment_movs.append(seg_mov)

        with open(concat_txt, "w", encoding="utf-8") as f:
            for s in segment_movs:
                f.write(f"file '{s.resolve()}'\n")

        run_media_subprocess(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-f", "concat", "-safe", "0", "-i", str(concat_txt),
                "-c", "copy", str(out_mov),
            ],
            timeout_sec=120.0,
            check=True,
        )
