"""
Self-Healing Single-Owner Headless Browser Render Worker (`studio_core/browser_worker.py`, v2.2.0)

Upgrades in v2.2.0:
- One dedicated background daemon thread (`_owner_thread`) exclusively initializes, owns,
  and tears down the browser API (`playwright` if installed, or `selenium` Headless Chromium
  with direct local `chromedriver` `Service` binding to bypass slow `selenium-manager` network probes).
- Explicit `set_page_load_timeout(12.0)` and `set_script_timeout(10.0)` so hung `data:` navigations
  never wedge the worker loop indefinitely.
- Self-Healing Watchdog (`force_restart`): if any render task times out or crashes the browser process,
  automatically recycles the browser worker and retries cleanly once so downstream episodes never deadlock!
"""
from __future__ import annotations

import atexit
from collections import OrderedDict
from concurrent.futures import Future, TimeoutError as FuturesTimeoutError
from dataclasses import dataclass
import base64
import json
import queue
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from .cache_and_jobs import DependencyCache, atomic_write_bytes, atomic_write_json
from .schemas import sha256_text


class LayoutReadabilityError(RuntimeError):
    """Raised when text density or overflow violates minimum readable typography floors."""


@dataclass
class BrowserRenderResult:
    png_path: Path
    cache_hit: bool
    backend: str
    owner_thread_id: int
    min_computed_font_px: float
    bounding_boxes: Dict[str, tuple[int, int, int, int]]


@dataclass
class _QueuedTask:
    html_content: str
    width: int
    height: int
    out_png: Path
    min_body_px: int
    min_heading_px: int
    future: Future


SYNC_READABILITY_AND_BOX_JS = """
const minBodyPx = arguments[0];
const minHeadingPx = arguments[1];
void document.body.offsetHeight;
const fontsReady = (!document.fonts || document.fonts.status === 'loaded');
const imgs = Array.from(document.images || []);
const imgsLoaded = imgs.every(img => img.complete);
if (!fontsReady || !imgsLoaded) {
  return { ready: false };
}
for (const img of imgs) {
  if (img.naturalWidth === 0) {
    return { ready: true, ok: false, reason: 'Broken or unloaded image asset: ' + (img.src || 'inline') };
  }
}
const checked = document.querySelectorAll('[data-check-overflow="1"]');
let minObservedPx = 999;
for (const el of checked) {
  const style = window.getComputedStyle(el);
  const fontPx = parseFloat(style.fontSize || '24');
  const role = el.getAttribute('data-type-role') || 'body';
  const floorPx = role === 'heading' ? minHeadingPx : minBodyPx;
  if (fontPx < minObservedPx) minObservedPx = fontPx;
  if (fontPx < floorPx - 0.5) {
    return {
      ready: true,
      ok: false,
      reason: 'Font size ' + fontPx + 'px below readability floor (' + floorPx + 'px) on .' + el.className
    };
  }
  if (el.scrollWidth > el.clientWidth + 4 || el.scrollHeight > el.clientHeight + 4) {
    return {
      ready: true,
      ok: false,
      reason: 'Layout overflow on .' + el.className + ' (scroll=' + el.scrollWidth + 'x' + el.scrollHeight + ' > client=' + el.clientWidth + 'x' + el.clientHeight + ')'
    };
  }
}
const boxes = {};
document.querySelectorAll('[data-region-id]').forEach((el) => {
  const r = el.getBoundingClientRect();
  boxes[el.getAttribute('data-region-id')] = [
    Math.round(r.left), Math.round(r.top), Math.round(r.right), Math.round(r.bottom)
  ];
});
return { ready: true, ok: true, minFontPx: minObservedPx === 999 ? minBodyPx : minObservedPx, boxes: boxes };
"""


PW_CHECK_ONLY_JS = """async ({minBody, minHead}) => {
    if (document.fonts && document.fonts.ready) await document.fonts.ready;
    const imgs = Array.from(document.images || []);
    if (imgs.some(i => !i.complete)) {
        await Promise.all(imgs.map(img => img.complete ? Promise.resolve() : new Promise(res => { img.onload = res; img.onerror = res; })));
    }
    for (const img of imgs) {
        if (!img.complete || img.naturalWidth === 0) {
            return { ok: false, reason: 'Unloaded image: ' + img.src };
        }
    }
    const checked = document.querySelectorAll('[data-check-overflow="1"]');
    let minPx = 999;
    for (const el of checked) {
        const px = parseFloat(window.getComputedStyle(el).fontSize || '24');
        const floor = (el.getAttribute('data-type-role') === 'heading') ? minHead : minBody;
        if (px < minPx) minPx = px;
        if (px < floor - 0.5) return { ok: false, reason: 'Font ' + px + 'px < floor ' + floor + 'px' };
        if (el.scrollWidth > el.clientWidth + 4 || el.scrollHeight > el.clientHeight + 4) {
            return { ok: false, reason: 'Overflow in .' + el.className };
        }
    }
    const boxes = {};
    document.querySelectorAll('[data-region-id]').forEach(el => {
        const r = el.getBoundingClientRect();
        boxes[el.getAttribute('data-region-id')] = [Math.round(r.left), Math.round(r.top), Math.round(r.right), Math.round(r.bottom)];
    });
    return { ok: true, minFontPx: minPx === 999 ? minBody : minPx, boxes: boxes };
}"""

PW_INLINE_DOM_SWAP_AND_CHECK_JS = """async ({html, minBody, minHead}) => {
    const doc = new DOMParser().parseFromString(html, 'text/html');
    const syncAttrs = (dst, src) => {
        for (const name of dst.getAttributeNames()) {
            dst.removeAttribute(name);
        }
        if (src) {
            for (const attr of Array.from(src.attributes)) {
                dst.setAttribute(attr.name, attr.value);
            }
        }
    };
    syncAttrs(document.documentElement, doc.documentElement);
    syncAttrs(document.head, doc.head);
    document.head.innerHTML = doc.head ? doc.head.innerHTML : '';
    syncAttrs(document.body, doc.body);
    document.body.innerHTML = doc.body ? doc.body.innerHTML : '';
    void document.body.offsetHeight;
    if (document.fonts && document.fonts.ready) await document.fonts.ready;
    const imgs = Array.from(document.images || []);
    if (imgs.some(i => !i.complete)) {
        await Promise.all(imgs.map(img => img.complete ? Promise.resolve() : new Promise(res => { img.onload = res; img.onerror = res; })));
    }
    for (const img of imgs) {
        if (!img.complete || img.naturalWidth === 0) {
            return { ok: false, reason: 'Unloaded image: ' + img.src };
        }
    }
    const checked = document.querySelectorAll('[data-check-overflow="1"]');
    let minPx = 999;
    for (const el of checked) {
        const px = parseFloat(window.getComputedStyle(el).fontSize || '24');
        const floor = (el.getAttribute('data-type-role') === 'heading') ? minHead : minBody;
        if (px < minPx) minPx = px;
        if (px < floor - 0.5) return { ok: false, reason: 'Font ' + px + 'px < floor ' + floor + 'px' };
        if (el.scrollWidth > el.clientWidth + 4 || el.scrollHeight > el.clientHeight + 4) {
            return { ok: false, reason: 'Overflow in .' + el.className };
        }
    }
    const boxes = {};
    document.querySelectorAll('[data-region-id]').forEach(el => {
        const r = el.getBoundingClientRect();
        boxes[el.getAttribute('data-region-id')] = [Math.round(r.left), Math.round(r.top), Math.round(r.right), Math.round(r.bottom)];
    });
    return { ok: true, minFontPx: minPx === 999 ? minBody : minPx, boxes: boxes };
}"""

SEL_INLINE_DOM_SWAP_JS = """
const html = arguments[0];
const doc = new DOMParser().parseFromString(html, 'text/html');
const syncAttrs = (dst, src) => {
  for (const name of dst.getAttributeNames()) dst.removeAttribute(name);
  if (src) {
    for (const attr of Array.from(src.attributes)) dst.setAttribute(attr.name, attr.value);
  }
};
syncAttrs(document.documentElement, doc.documentElement);
syncAttrs(document.head, doc.head);
document.head.innerHTML = doc.head ? doc.head.innerHTML : '';
syncAttrs(document.body, doc.body);
document.body.innerHTML = doc.body ? doc.body.innerHTML : '';
void document.body.offsetHeight;
"""

_WARM_SHELL_HTML = "<!DOCTYPE html><html><head><meta charset='utf-8'></head><body></body></html>"


class SingleOwnerBrowserWorker:
    RENDERER_VERSION = "2.2.0"
    MAX_VIEWPORT_POOL = 8

    def __init__(self, cache: Optional[DependencyCache] = None, max_queue: int = 64):
        self.cache = cache
        self._queue: queue.Queue[Optional[_QueuedTask]] = queue.Queue(maxsize=max_queue)
        self._thread: Optional[threading.Thread] = None
        self._started = threading.Event()
        self._startup_error: Optional[BaseException] = None
        self._lock = threading.Lock()
        self.backend_name = "uninitialized"
        self.owner_thread_ident: Optional[int] = None

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._started.clear()
            self._startup_error = None
            self._queue = queue.Queue(maxsize=self._queue.maxsize)
            self._thread = threading.Thread(
                target=self._worker_loop,
                name="StudioSingleOwnerBrowserWorker",
                daemon=True,
            )
            self._thread.start()
        if not self._started.wait(timeout=20.0):
            raise RuntimeError("Browser worker timed out during headless browser startup (20s).")
        if self._startup_error is not None:
            raise RuntimeError(f"Browser worker failed to start: {self._startup_error}") from self._startup_error

    def stop(self) -> None:
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                return
            try:
                self._queue.put_nowait(None)
            except queue.Full:
                pass
            self._thread.join(timeout=5.0)
            self._thread = None

    def force_restart(self) -> None:
        """Detaches any wedged browser worker thread and spins up a clean headless Chromium session."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                try:
                    self._queue.put_nowait(None)
                except queue.Full:
                    pass
            self._thread = None
        self.start()

    def render_html_to_png(
        self,
        component_id: str,
        html_content: str,
        out_png: Path,
        width: int = 1920,
        height: int = 1080,
        min_body_px: int = 20,
        min_heading_px: int = 28,
        extra_cache_meta: Optional[Dict[str, Any]] = None,
    ) -> BrowserRenderResult:
        key_material = {
            "renderer_version": self.RENDERER_VERSION,
            "component_id": component_id,
            "html_sha256": sha256_text(html_content),
            "width": width,
            "height": height,
            "min_body_px": min_body_px,
            "min_heading_px": min_heading_px,
            "meta": extra_cache_meta or {},
        }
        active_cache = self.cache
        if active_cache is not None:
            cached_png = active_cache.lookup("graphics_png", key_material, ".png", record_stats=True)
            cached_meta_p = cached_png.with_suffix(".boxes.json") if cached_png else None
            if cached_png is not None:
                out_png.parent.mkdir(parents=True, exist_ok=True)
                if cached_png.resolve() != out_png.resolve():
                    shutil.copy2(cached_png, out_png)
                boxes = {}
                min_px = float(min_body_px)
                if cached_meta_p and cached_meta_p.exists():
                    m = json.loads(cached_meta_p.read_text(encoding="utf-8"))
                    boxes = {k: tuple(v) for k, v in m.get("boxes", {}).items()}
                    min_px = float(m.get("min_font_px", min_body_px))
                return BrowserRenderResult(
                    png_path=out_png,
                    cache_hit=True,
                    backend=self.backend_name or "cached_chromium",
                    owner_thread_id=self.owner_thread_ident or 0,
                    min_computed_font_px=min_px,
                    bounding_boxes=boxes,
                )

        res: Optional[BrowserRenderResult] = None
        for attempt in range(2):
            self.start()
            fut: Future = Future()
            self._queue.put(
                _QueuedTask(
                    html_content=html_content,
                    width=width,
                    height=height,
                    out_png=out_png,
                    min_body_px=min_body_px,
                    min_heading_px=min_heading_px,
                    future=fut,
                )
            )
            try:
                res = fut.result(timeout=20.0)
                break
            except LayoutReadabilityError:
                raise
            except (FuturesTimeoutError, TimeoutError, Exception) as exc:
                if attempt == 0:
                    self.force_restart()
                else:
                    raise RuntimeError(f"Browser render failed after worker recycle ({component_id}): {exc}") from exc

        assert res is not None
        if active_cache is not None:
            c_png = active_cache.store_artifact(
                "graphics_png",
                key_material,
                ".png",
                producer_fn=lambda tmp_p: shutil.copy2(out_png, tmp_p),
            )
            atomic_write_json(
                c_png.with_suffix(".boxes.json"),
                {"boxes": res.bounding_boxes, "min_font_px": res.min_computed_font_px},
            )
        return res

    def _worker_loop(self) -> None:
        self.owner_thread_ident = threading.get_ident()
        pw_ctx = None
        pw_browser = None
        pw_pool: "OrderedDict[Tuple[int, int], Tuple[Any, Any]]" = OrderedDict()
        sel_driver = None
        sel_state: Dict[str, Any] = {"viewport": None, "warm": False}

        def _get_or_create_pw_page(w: int, h: int, reset: bool = False) -> Any:
            vp_key = (int(w), int(h))
            existing = pw_pool.get(vp_key)
            if existing is not None:
                ctx_obj, page_obj = existing
                if not reset and not page_obj.is_closed():
                    pw_pool.move_to_end(vp_key)
                    return page_obj
                pw_pool.pop(vp_key, None)
                try:
                    page_obj.close()
                except Exception:
                    pass
                try:
                    ctx_obj.close()
                except Exception:
                    pass

            assert pw_browser is not None
            new_ctx = pw_browser.new_context(viewport={"width": vp_key[0], "height": vp_key[1]}, device_scale_factor=1)
            new_page = new_ctx.new_page()
            new_page.set_default_timeout(12000)
            new_page.set_content(_WARM_SHELL_HTML, wait_until="domcontentloaded")
            pw_pool[vp_key] = (new_ctx, new_page)
            while len(pw_pool) > self.MAX_VIEWPORT_POOL:
                _, (old_ctx, old_page) = pw_pool.popitem(last=False)
                try:
                    old_page.close()
                except Exception:
                    pass
                try:
                    old_ctx.close()
                except Exception:
                    pass
            return new_page

        try:
            try:
                from playwright.sync_api import sync_playwright  # type: ignore

                pw_ctx = sync_playwright().start()
                pw_browser = pw_ctx.chromium.launch(headless=True)
                _get_or_create_pw_page(1920, 1080)
                self.backend_name = "playwright_chromium"
            except Exception:
                from selenium import webdriver
                from selenium.webdriver.chrome.options import Options
                from selenium.webdriver.chrome.service import Service

                opts = Options()
                opts.add_argument("--headless=new")
                opts.add_argument("--no-sandbox")
                opts.add_argument("--disable-dev-shm-usage")
                opts.add_argument("--disable-gpu")
                opts.add_argument("--disable-background-networking")
                opts.add_argument("--hide-scrollbars")
                opts.add_argument("--force-device-scale-factor=1")
                opts.add_argument("--default-background-color=00000000")
                opts.add_argument("--window-size=1920,1080")
                cd_bin = shutil.which("chromedriver")
                if cd_bin:
                    sel_driver = webdriver.Chrome(service=Service(executable_path=cd_bin), options=opts)
                else:
                    sel_driver = webdriver.Chrome(options=opts)
                sel_driver.set_page_load_timeout(12.0)
                sel_driver.set_script_timeout(10.0)
                self.backend_name = "selenium_headless_chromium"

            self._started.set()
        except BaseException as exc:
            self._startup_error = exc
            self._started.set()
            return

        try:
            while True:
                task = self._queue.get()
                if task is None:
                    break
                try:
                    if pw_browser is not None:
                        has_script = "<script" in task.html_content.lower()
                        page = _get_or_create_pw_page(task.width, task.height, reset=has_script)
                        result = self._capture_via_playwright(page, task, use_dom_swap=not has_script)
                        if has_script:
                            _get_or_create_pw_page(task.width, task.height, reset=True)
                    else:
                        result = self._capture_via_selenium(sel_driver, task, sel_state)
                    task.future.set_result(result)
                except BaseException as exc:
                    task.future.set_exception(exc)
                finally:
                    self._queue.task_done()
        finally:
            for ctx_obj, page_obj in list(pw_pool.values()):
                try:
                    page_obj.close()
                except Exception:
                    pass
                try:
                    ctx_obj.close()
                except Exception:
                    pass
            pw_pool.clear()
            if pw_browser is not None:
                try:
                    pw_browser.close()
                except Exception:
                    pass
            if pw_ctx is not None:
                try:
                    pw_ctx.stop()
                except Exception:
                    pass
            if sel_driver is not None:
                try:
                    sel_driver.quit()
                except Exception:
                    pass

    def _capture_via_playwright(self, page: Any, task: _QueuedTask, use_dom_swap: bool = True) -> BrowserRenderResult:
        if use_dom_swap:
            check = page.evaluate(
                PW_INLINE_DOM_SWAP_AND_CHECK_JS,
                {"html": task.html_content, "minBody": task.min_body_px, "minHead": task.min_heading_px},
            )
        else:
            page.set_content(task.html_content, wait_until="load")
            check = page.evaluate(
                PW_CHECK_ONLY_JS,
                {"minBody": task.min_body_px, "minHead": task.min_heading_px},
            )
        if not check.get("ok"):
            raise LayoutReadabilityError(str(check.get("reason")))
        png_bytes = page.screenshot(type="png", omit_background=True)
        atomic_write_bytes(task.out_png, png_bytes)
        return BrowserRenderResult(
            png_path=task.out_png,
            cache_hit=False,
            backend=self.backend_name,
            owner_thread_id=threading.get_ident(),
            min_computed_font_px=float(check.get("minFontPx", task.min_body_px)),
            bounding_boxes={k: tuple(v) for k, v in (check.get("boxes") or {}).items()},
        )

    def _capture_via_selenium(
        self,
        driver: Any,
        task: _QueuedTask,
        sel_state: Optional[Dict[str, Any]] = None,
    ) -> BrowserRenderResult:
        state = sel_state if sel_state is not None else {"viewport": None, "warm": False}
        vp = (int(task.width), int(task.height))
        if state.get("viewport") != vp:
            driver.execute_cdp_cmd(
                "Emulation.setDeviceMetricsOverride",
                {"width": vp[0], "height": vp[1], "deviceScaleFactor": 1, "mobile": False},
            )
            driver.execute_cdp_cmd(
                "Emulation.setDefaultBackgroundColorOverride",
                {"color": {"r": 0, "g": 0, "b": 0, "a": 0}},
            )
            state["viewport"] = vp

        has_script = "<script" in task.html_content.lower()
        if not has_script:
            if not state.get("warm"):
                b64_shell = base64.b64encode(_WARM_SHELL_HTML.encode("utf-8")).decode("ascii")
                driver.get(f"data:text/html;charset=utf-8;base64,{b64_shell}")
                state["warm"] = True
            driver.execute_script(SEL_INLINE_DOM_SWAP_JS, task.html_content)
        else:
            b64_html = base64.b64encode(task.html_content.encode("utf-8")).decode("ascii")
            driver.get(f"data:text/html;charset=utf-8;base64,{b64_html}")
            state["warm"] = False

        check = None
        for _ in range(50):
            check = driver.execute_script(SYNC_READABILITY_AND_BOX_JS, task.min_body_px, task.min_heading_px)
            if check and check.get("ready"):
                break
            time.sleep(0.02)
        if not check or not check.get("ok"):
            raise LayoutReadabilityError(str((check or {}).get("reason", "Unknown layout error")))
        shot = driver.execute_cdp_cmd(
            "Page.captureScreenshot",
            {
                "format": "png",
                "clip": {"x": 0, "y": 0, "width": task.width, "height": task.height, "scale": 1},
                "captureBeyondViewport": False,
            },
        )
        png_bytes = base64.b64decode(shot["data"])
        atomic_write_bytes(task.out_png, png_bytes)
        return BrowserRenderResult(
            png_path=task.out_png,
            cache_hit=False,
            backend=self.backend_name,
            owner_thread_id=threading.get_ident(),
            min_computed_font_px=float(check.get("minFontPx", task.min_body_px)),
            bounding_boxes={k: tuple(v) for k, v in (check.get("boxes") or {}).items()},
        )


_GLOBAL_WORKER: Optional[SingleOwnerBrowserWorker] = None
_GLOBAL_LOCK = threading.Lock()


def _shutdown_shared_browser_worker() -> None:
    global _GLOBAL_WORKER
    with _GLOBAL_LOCK:
        worker = _GLOBAL_WORKER
        _GLOBAL_WORKER = None
    if worker is not None:
        try:
            worker.stop()
        except Exception:
            pass


atexit.register(_shutdown_shared_browser_worker)


def get_shared_browser_worker() -> SingleOwnerBrowserWorker:
    global _GLOBAL_WORKER
    with _GLOBAL_LOCK:
        if _GLOBAL_WORKER is None or _GLOBAL_WORKER._thread is None or not _GLOBAL_WORKER._thread.is_alive():
            _GLOBAL_WORKER = SingleOwnerBrowserWorker(cache=None)
            _GLOBAL_WORKER.start()
        return _GLOBAL_WORKER
