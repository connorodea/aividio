"""HTTP client for the Video Studio API plus local CLI config."""

import json
import os
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import httpx

CONFIG_PATH = Path(os.environ.get("VS_CLI_CONFIG", Path.home() / ".config" / "video-studio" / "config.json"))


class ClientError(RuntimeError):
    """An API or transport failure. `status` is the HTTP status (None for network errors); `retry_after` is the
    server's Retry-After hint in seconds, when it sent one; `code` is the structured error code when present."""

    def __init__(
        self,
        message: str,
        status: int | None = None,
        retry_after: float | None = None,
        code: str | None = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after
        self.code = code
        self.request_id = request_id


@dataclass
class ClientConfig:
    url: str
    api_key: str

    @classmethod
    def load(cls, url: str | None = None, api_key: str | None = None) -> "ClientConfig":
        resolved_url = url or os.environ.get("VS_API_URL")
        resolved_key = api_key or os.environ.get("VS_API_KEY")
        if CONFIG_PATH.exists():
            data = json.loads(CONFIG_PATH.read_text())
            resolved_url = resolved_url or data.get("url")
            resolved_key = resolved_key or data.get("api_key")
        if not resolved_url or not resolved_key:
            raise ClientError(
                "not logged in: run `video-studio login --url <api> ` or set VS_API_URL and VS_API_KEY",
                code="not_logged_in",
            )
        return cls(resolved_url.rstrip("/"), resolved_key)

    def save(self) -> Path:
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = CONFIG_PATH.with_suffix(".tmp")
        # Created 0600 (the umask can only narrow it), so the key is never readable by others, even briefly.
        fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, stat.S_IRUSR | stat.S_IWUSR)
        with os.fdopen(fd, "w") as fh:
            os.fchmod(fh.fileno(), stat.S_IRUSR | stat.S_IWUSR)  # an older .tmp left behind keeps its own mode
            fh.write(json.dumps({"url": self.url, "api_key": self.api_key}))
        tmp.replace(CONFIG_PATH)
        return CONFIG_PATH


class Client:
    def __init__(
        self,
        cfg: ClientConfig,
        http: httpx.Client | None = None,
        idempotency_key: str | None = None,
        timeout: float | None = None,
    ) -> None:
        self.cfg = cfg
        self.idempotency_key = idempotency_key
        self._explicit_timeout: float | None = float(timeout) if timeout is not None else None
        self.timeout: float = 30.0 if timeout is None else float(timeout)
        headers = {"Authorization": f"Bearer {cfg.api_key}"} if cfg.api_key else {}
        self.http = http or httpx.Client(base_url=cfg.url, timeout=self.timeout, headers=headers)
        if timeout is not None and http is not None:
            self.set_timeout(self.timeout)
        if idempotency_key:
            self.set_idempotency_key(idempotency_key)

    def _get(self, path: str, **kw) -> httpx.Response:
        """GETs are idempotent, so retry transport errors (e.g. a keep-alive connection the server just closed)."""
        for attempt in range(3):
            try:
                return self.http.get(path, **kw)
            except httpx.TransportError:
                if attempt == 2:
                    raise
                time.sleep(0.5 * (attempt + 1))
        raise AssertionError("unreachable")

    def _check(self, r: httpx.Response) -> dict | list:
        if r.is_error:
            code = None
            body = None
            try:
                body = r.json()
                detail = body.get("detail") if isinstance(body, dict) else body
                if isinstance(detail, dict):
                    code = detail.get("code")
                    detail = detail.get("message") or detail.get("detail") or detail
                elif isinstance(body, dict):
                    code = body.get("code")
            except ValueError:
                detail = r.text[:200]
            retry = r.headers.get("Retry-After")
            request_id = r.headers.get("X-Request-Id") or (body.get("request_id") if isinstance(body, dict) else None)
            raise ClientError(
                f"HTTP {r.status_code}: {detail}",
                status=r.status_code,
                retry_after=float(retry) if retry and retry.replace(".", "", 1).isdigit() else None,
                code=code if isinstance(code, str) else None,
                request_id=request_id if isinstance(request_id, str) else None,
            )
        return r.json()

    def health(self) -> dict:
        return self._check(self._get("/health"))

    def ready(self) -> dict:
        """Readiness of the API and its dependencies. A 503 still carries the per-dependency body, so return it."""
        r = self._get("/ready")
        if r.status_code == 503:
            return r.json()
        return self._check(r)

    def probe(self) -> tuple[dict, float, str | None]:
        """GET /health and return (body, round-trip seconds, the server's Date header) for latency/clock checks."""
        started = time.perf_counter()
        r = self._get("/health")
        elapsed = time.perf_counter() - started
        return self._check(r), elapsed, r.headers.get("Date")

    def account(self) -> dict:
        return self._check(self._get("/v1/account"))

    def edit(self, job_id: str, captions: list[dict], caption_style: dict | None = None) -> dict:
        body: dict = {"captions": captions}
        if caption_style:
            body["caption_style"] = caption_style
        return self._check(self.http.post(f"/v1/jobs/{job_id}/edits", json=body))

    def create_job(
        self,
        topic: str,
        idempotency_key: str | None = None,
        template: str = "bold",
        script: str | None = None,
        voice: str | None = None,
        speed: float | None = None,
        transition: str | None = None,
        effects: bool | None = None,
        voiceover_upload_id: str | None = None,
        caption_style: str | None = None,
        caption_font: str | None = None,
        caption_emoji: bool | None = None,
        visuals: str | None = None,
        visual_style: str | None = None,
        quality_tier: str | None = None,
        webhook_url: str | None = None,
        preset_id: str | None = None,
        brand_kit_id: str | None = None,
    ) -> dict:
        """Only options that are set are sent, so the server's defaults apply otherwise. With a preset or brand kit
        the default template "bold" is not sent, so the saved template can apply; name another template to override."""
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else {}
        options = {
            "visuals": visuals,
            "visual_style": visual_style,
            "quality_tier": quality_tier,
            "script": script,
            "voice": voice,
            "speed": speed,
            "transition": transition,
            "effects": effects,
            "voiceover_upload_id": voiceover_upload_id,
            "caption_style": caption_style,
            "caption_font": caption_font,
            "caption_emoji": caption_emoji,
            "webhook_url": webhook_url,
            "preset_id": preset_id,
            "brand_kit_id": brand_kit_id,
        }
        body = {"topic": topic, **{k: v for k, v in options.items() if v is not None}}
        if not ((preset_id or brand_kit_id) and template == "bold"):
            body["template"] = template
        return self._check(self.http.post("/v1/jobs", json=body, headers=headers))

    def presets(self, kind: str | None = None) -> list:
        return self._check(self._get("/v1/presets", params={"kind": kind} if kind else None))

    def create_preset(self, kind: str, name: str, config: dict) -> dict:
        return self._check(self.http.post("/v1/presets", json={"kind": kind, "name": name, "config": config}))

    def delete_preset(self, preset_id: str) -> dict:
        return self._check(self.http.delete(f"/v1/presets/{preset_id}"))

    def caption_styles(self) -> list:
        return self._check(self._get("/v1/caption-styles"))

    def caption_style_preview(self, style_id: str, dest: Path) -> Path:
        r = self._get(f"/v1/caption-styles/{style_id}/preview.png")
        if r.is_error:
            self._check(r)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(r.content)
        return dest

    def create_draft(self, topic: str, script: str | None = None, style: str | None = None) -> dict:
        body = {"topic": topic, "script": script, "style": style}
        return self._check(self.http.post("/v1/drafts", json={k: v for k, v in body.items() if v is not None}))

    def drafts(self, limit: int = 50) -> list:
        return self._check(self._get("/v1/drafts", params={"limit": limit}))

    def draft(self, draft_id: str) -> dict:
        return self._check(self._get(f"/v1/drafts/{draft_id}"))

    def update_draft(self, draft_id: str, title: str | None = None, script: str | None = None) -> dict:
        body = {"title": title, "script": script}
        return self._check(
            self.http.patch(f"/v1/drafts/{draft_id}", json={k: v for k, v in body.items() if v is not None})
        )

    def delete_draft(self, draft_id: str) -> None:
        r = self.http.delete(f"/v1/drafts/{draft_id}")
        if r.is_error:
            self._check(r)

    def render_draft(
        self,
        draft_id: str,
        template: str | None = None,
        transition: str | None = None,
        effects: bool | None = None,
        voice: str | None = None,
        speed: float | None = None,
        visuals: str | None = None,
        visual_style: str | None = None,
        quality_tier: str | None = None,
        caption_style: str | None = None,
        caption_font: str | None = None,
        caption_emoji: bool | None = None,
    ) -> dict:
        """Only options that are set are sent, so the server's defaults apply otherwise."""
        options = {
            "template": template,
            "transition": transition,
            "effects": effects,
            "voice": voice,
            "speed": speed,
            "visuals": visuals,
            "visual_style": visual_style,
            "quality_tier": quality_tier,
            "caption_style": caption_style,
            "caption_font": caption_font,
            "caption_emoji": caption_emoji,
        }
        body = {k: v for k, v in options.items() if v is not None}
        return self._check(self.http.post(f"/v1/drafts/{draft_id}/render", json=body))

    def caption_fonts(self) -> list:
        return self._check(self._get("/v1/caption-fonts"))

    def get_font(self, font_id: str) -> dict:
        return self._check(self._get(f"/v1/caption-fonts/{font_id}"))

    def upload_caption_font(self, path: Path, license_attestation: str, name: str = "") -> dict:
        params = {"filename": path.name, "license_attestation": license_attestation, "name": name}
        r = self.http.post("/v1/caption-fonts", params=params, content=path.read_bytes(), timeout=60)
        return self._check(r)

    def delete_caption_font(self, font_id: str) -> dict:
        return self._check(self.http.delete(f"/v1/caption-fonts/{font_id}"))

    def assets(self) -> list:
        return self._check(self._get("/v1/assets"))

    def upload_asset(self, path: Path, tags: str = "", license: str = "", author: str = "") -> dict:
        params = {"filename": path.name, "tags": tags, "license": license, "author": author}
        return self._check(self.http.post("/v1/assets", params=params, content=path.read_bytes(), timeout=600))

    def delete_asset(self, name: str) -> dict:
        return self._check(self.http.delete(f"/v1/assets/{name}"))

    def keys(self) -> list:
        return self._check(self._get("/v1/keys"))

    def create_key(self) -> dict:
        """A new API key for this tenant; `api_key` in the answer is the raw key, shown only this once."""
        return self._check(self.http.post("/v1/keys"))

    def revoke_key(self, key_id: str, confirm_self: bool = False) -> dict:
        params = {"confirm_self": "true"} if confirm_self else None
        return self._check(self.http.post(f"/v1/keys/{key_id}/revoke", params=params))

    def rotate_key(self, key_id: str) -> dict:
        """Replace `key_id` with a new API key in one step; `api_key` in the answer is shown only this once."""
        return self._check(self.http.post(f"/v1/keys/{key_id}/rotate"))

    def create_webhook_secret(self) -> dict:
        return self._check(self.http.post("/v1/webhooks/secret"))

    def webhook_secret(self) -> dict:
        return self._check(self._get("/v1/webhooks/secret"))

    def job_webhook(self, job_id: str) -> dict:
        return self._check(self._get(f"/v1/jobs/{job_id}/webhook"))

    def channels(self) -> list:
        return self._check(self._get("/v1/channels"))

    def channel(self, profile_id: str) -> dict:
        return self._check(self._get(f"/v1/channels/{profile_id}"))

    def create_channel(self, body: dict) -> dict:
        return self._check(self.http.post("/v1/channels", json=body))

    def update_channel(self, profile_id: str, body: dict) -> dict:
        return self._check(self.http.patch(f"/v1/channels/{profile_id}", json=body))

    def channel_version(self, profile_id: str, version: int) -> dict:
        return self._check(self._get(f"/v1/channels/{profile_id}/versions/{version}"))

    def put_channel_credential(self, profile_id: str, credential: dict) -> dict:
        return self._check(self.http.put(f"/v1/channels/{profile_id}/credential", json=credential))

    def delete_channel_credential(self, profile_id: str) -> None:
        r = self.http.delete(f"/v1/channels/{profile_id}/credential")
        if r.is_error:
            self._check(r)

    def commission_run(self, body: dict) -> dict:
        return self._check(self.http.post("/v1/commissioning/runs", json=body))

    def commissions(self, run_id: str | None = None, status: str | None = None) -> list:
        params = {k: v for k, v in (("run_id", run_id), ("status", status)) if v}
        return self._check(self._get("/v1/commissioning/commissions", params=params))

    def commission(self, commission_id: str) -> dict:
        return self._check(self._get(f"/v1/commissioning/commissions/{commission_id}"))

    def commission_decide(self, commission_id: str, body: dict) -> dict:
        return self._check(self.http.post(f"/v1/commissioning/commissions/{commission_id}/decisions", json=body))

    def commission_submit(self, commission_id: str, revision: int) -> dict:
        return self._check(self.http.post(f"/v1/commissioning/commissions/{commission_id}/revisions/{revision}/submit"))

    def commission_brief(self, commission_id: str) -> dict:
        return self._check(self._get(f"/v1/commissioning/commissions/{commission_id}/brief"))

    def commission_dispatch(self, commission_id: str, body: dict, idempotency_key: str) -> dict:
        return self._check(
            self.http.post(
                f"/v1/commissioning/commissions/{commission_id}/dispatch",
                json=body,
                headers={"Idempotency-Key": idempotency_key},
            )
        )

    def commission_receipt(self, receipt_id: str) -> dict:
        return self._check(self._get(f"/v1/commissioning/receipts/{receipt_id}"))

    def publications(self, channel_id: str | None = None, state: str | None = None, limit: int = 100) -> list:
        params: dict = {"limit": limit}
        if channel_id:
            params["channel_id"] = channel_id
        if state:
            params["state"] = state
        return self._check(self._get("/v1/publications", params=params))

    def publication(self, pub_id: str) -> dict:
        return self._check(self._get(f"/v1/publications/{pub_id}"))

    def create_publication(self, body: dict) -> dict:
        return self._check(self.http.post("/v1/publications", json=body))

    def update_publication(self, pub_id: str, body: dict) -> dict:
        return self._check(self.http.patch(f"/v1/publications/{pub_id}", json=body))

    def publication_action(self, pub_id: str, action: str, body: dict | None = None) -> dict:
        """POST submit | approve | cancel | reconcile | resolve."""
        return self._check(self.http.post(f"/v1/publications/{pub_id}/{action}", json=body or {}))

    def voices(self) -> list:
        return self._check(self._get("/v1/voices"))

    def voice_preview(self, voice_id: str, dest: Path) -> Path:
        """Save the voice's preview WAV to `dest` (the server renders it once, then serves it from its cache)."""
        r = self._get(f"/v1/voices/{voice_id}/preview", timeout=120)
        if r.is_error:
            self._check(r)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(r.content)
        return dest

    def upload(self, path: Path, on_progress=lambda sent, total: None) -> dict:
        """Upload a video (or a .wav/.mp3/.m4a/.flac voiceover) in chunks, resuming from the server's offset after a
        dropped connection; then complete it."""
        total = path.stat().st_size
        up = self._check(self.http.post("/v1/uploads", json={"filename": path.name, "size_bytes": total}))
        offset, failures = 0, 0
        with path.open("rb") as f:
            while offset < total:
                f.seek(offset)
                chunk = f.read(up["chunk_size"])
                try:
                    r = self.http.patch(
                        f"/v1/uploads/{up['id']}", content=chunk, headers={"Upload-Offset": str(offset)}, timeout=120
                    )
                except httpx.TransportError:
                    failures += 1
                    if failures > 5:
                        raise
                    time.sleep(min(10, 2**failures))
                    offset = self._check(self._get(f"/v1/uploads/{up['id']}"))["received_bytes"]
                    continue
                if r.status_code == 409 and r.headers.get("Upload-Offset", "").isdigit():
                    offset = int(r.headers["Upload-Offset"])
                    continue
                offset = self._check(r)["received_bytes"]
                on_progress(offset, total)
        return self._check(self.http.post(f"/v1/uploads/{up['id']}/complete", timeout=300))

    def uploads(self, limit: int = 20) -> list:
        return self._check(self._get("/v1/uploads", params={"limit": limit}))

    def delete_upload(self, upload_id: str) -> dict:
        return self._check(self.http.delete(f"/v1/uploads/{upload_id}"))

    def create_caption_job(self, upload_id: str, options: dict | None = None) -> dict:
        body: dict = {"source_upload_id": upload_id}
        if options:
            body["captions"] = options
        return self._check(self.http.post("/v1/jobs", json=body))

    def export(self, job_id: str, preset: str) -> dict:
        return self._check(self.http.post(f"/v1/jobs/{job_id}/exports", json={"preset": preset}))

    def create_experiment(self, topic: str, templates: list[str]) -> dict:
        return self._check(self.http.post("/v1/experiments", json={"topic": topic, "templates": templates}))

    def record_observation(self, experiment_id: str, **numbers) -> dict:
        return self._check(self.http.post(f"/v1/experiments/{experiment_id}/observations", json=numbers))

    def experiment(self, experiment_id: str) -> dict:
        return self._check(self._get(f"/v1/experiments/{experiment_id}"))

    def analytics(self, days: int = 30) -> dict:
        return self._check(self._get("/v1/analytics", params={"days": days}))

    def recommendation(self, half_life_days: float = 30.0) -> dict:
        return self._check(self._get("/v1/recommendations", params={"half_life_days": half_life_days}))

    def visuals(self) -> dict:
        return self._check(self._get("/v1/visuals"))

    def templates(self) -> list:
        return self._check(self._get("/v1/templates"))

    def transitions(self) -> list:
        return self._check(self._get("/v1/transitions"))

    def catalog_models(self) -> list:
        return self._check(self._get("/v1/catalog/models"))

    def catalog_types(self) -> list:
        return self._check(self._get("/v1/catalog/types"))

    def catalog_type(self, type_id: str) -> dict:
        return self._check(self._get(f"/v1/catalog/types/{quote(type_id, safe='')}"))

    def make_like(self, type_id: str, topic: str | None = None) -> dict:
        """A ready-to-send prompt for a new video of this type (POST /v1/catalog/types/{id}/make-like)."""
        body = {"topic": topic} if topic else {}
        return self._check(self.http.post(f"/v1/catalog/types/{quote(type_id, safe='')}/make-like", json=body))

    def suggest_clips(
        self,
        *,
        srt: str | None = None,
        segments: list[dict] | None = None,
        min_seconds: int = 20,
        max_seconds: int = 60,
        count: int = 5,
    ) -> dict:
        body = {"min_seconds": min_seconds, "max_seconds": max_seconds, "count": count}
        if srt is not None:
            body["srt"] = srt
        if segments is not None:
            body["segments"] = segments
        return self._check(self.http.post("/v1/clips/suggest", json=body))

    def create_batch(
        self,
        name: str,
        topics: list[str],
        template: str = "bold",
        voice: str | None = None,
        speed: float | None = None,
        visuals: str | None = None,
        visual_style: str | None = None,
        quality_tier: str | None = None,
    ) -> dict:
        body = {"name": name, "topics": topics, "template": template}
        body.update(
            {
                k: v
                for k, v in (
                    ("voice", voice),
                    ("speed", speed),
                    ("visuals", visuals),
                    ("visual_style", visual_style),
                    ("quality_tier", quality_tier),
                )
                if v is not None
            }
        )
        return self._check(self.http.post("/v1/batches", json=body))

    def batch(self, batch_id: str) -> dict:
        return self._check(self._get(f"/v1/batches/{batch_id}"))

    def creative_elements(self, library_id: str | None = None, *, offset: int = 0, limit: int = 25) -> list:
        params: dict = {"offset": offset, "limit": limit}
        if library_id is not None:
            params["library_id"] = library_id
        return self._check(self._get("/v1/creative/elements", params=params))

    def creative_element(self, library_id: str, design_id: str, revision: int) -> dict:
        path = "/".join(quote(str(part), safe="") for part in (library_id, design_id, revision))
        return self._check(self._get(f"/v1/creative/elements/{path}"))

    def estimate_creative_render(self, request: dict) -> dict:
        """Validate a render without queuing a job or reserving quota."""
        return self._check(self.http.post("/v1/creative/renders/estimate", json=request))

    def submit_creative_render(self, request: dict, *, idempotency_key: str) -> dict:
        """Queue a render from a saved design revision. Poll its job ID with wait()."""
        return self._check(
            self.http.post("/v1/creative/renders", json=request, headers={"Idempotency-Key": idempotency_key})
        )

    def submit_creative_batch(self, request: dict, *, idempotency_key: str) -> dict:
        """Queue CSV or JSON text with its bindings, returning a receipt with one entry per row."""
        return self._check(
            self.http.post("/v1/creative/batches", json=request, headers={"Idempotency-Key": idempotency_key})
        )

    def creative_batches(self, limit: int = 20, before: str | None = None) -> list:
        params: dict = {"limit": limit}
        if before is not None:
            params["before"] = before
        return self._check(self._get("/v1/creative/batches", params=params))

    def creative_batch(self, batch_id: str) -> dict:
        return self._check(self._get(f"/v1/creative/batches/{quote(batch_id, safe='')}"))

    def cancel_creative_batch(self, batch_id: str) -> dict:
        return self._check(self.http.post(f"/v1/creative/batches/{quote(batch_id, safe='')}/cancel"))

    def job(self, job_id: str) -> dict:
        return self._check(self._get(f"/v1/jobs/{job_id}"))

    def wait(self, job_id: str, timeout_s: float = 3600, poll_s: float = 3, sleep=time.sleep) -> dict:
        """Poll a job until it leaves queued/running; raise ClientError if it fails, is cancelled or times out."""
        deadline = time.monotonic() + timeout_s
        while True:
            job = self.job(job_id)
            if job["status"] == "succeeded":
                return job
            if job["status"] in ("failed", "cancelled"):
                raise ClientError(f"job {job_id} {job['status']}: {job.get('error') or job.get('detail') or ''}")
            if time.monotonic() >= deadline:
                raise ClientError(f"job {job_id} still {job['status']} after {timeout_s:.0f}s", code="timeout")
            sleep(poll_s)

    def jobs(self, limit: int = 20, before: str | None = None) -> list:
        params: dict = {"limit": limit}
        if before:
            params["before"] = before
        return self._check(self._get("/v1/jobs", params=params))

    def cancel(self, job_id: str) -> dict:
        return self._check(self.http.post(f"/v1/jobs/{job_id}/cancel"))

    def purge(self, job_id: str) -> dict:
        return self._check(self.http.post(f"/v1/jobs/{job_id}/purge", json={"confirm_downloaded": True}))

    def files(self, job_id: str) -> dict:
        return self._check(self._get(f"/v1/jobs/{job_id}/files"))["files"]

    def download(self, url: str, dest: Path) -> Path:
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".part")
        # Signed URLs carry their own auth; never send the API key to them.
        dl_timeout = self._explicit_timeout if self._explicit_timeout is not None else 120
        with httpx.stream("GET", url, timeout=dl_timeout) as r:
            if r.is_error:
                raise ClientError(f"download failed: HTTP {r.status_code}")
            with tmp.open("wb") as f:
                for chunk in r.iter_bytes():
                    f.write(chunk)
        tmp.replace(dest)
        return dest

    # ---------- studio (docs/AGENT_API.md) ----------

    def studio(
        self, method: str, path: str, *, json: dict | None = None, params: dict | None = None, **kw
    ) -> dict | list:
        """One studio call, answered as parsed JSON. Writes send `json`; GETs retry transport errors."""
        if method == "GET":
            return self._check(self._get(path, params=params, **kw))
        return self._check(self.http.request(method, path, json=json, params=params, **kw))

    def studio_text(self, path: str, params: dict | None = None) -> str:
        """A studio GET whose answer is a file, not JSON: a transcript as text or srt, a timeline."""
        r = self._get(path, params=params)
        if r.is_error:
            self._check(r)
        return r.text

    def upload_media(self, path: Path, name: str | None = None, folder: str = "/") -> dict:
        """Send a whole file in one multipart request and get its project."""
        data = {"folder": folder, **({"name": name} if name else {})}
        with path.open("rb") as f:
            return self._check(
                self.http.post("/v1/studio/media", files={"file": (path.name, f)}, data=data, timeout=600)
            )

    # ---------- the agent: the same session API the dashboard uses (docs/AGENT.md) ----------

    def agent_status(self) -> dict:
        """`available` is false while the agent is off on the server; `reason` says why."""
        return self._check(self._get("/v1/agent/status"))

    def agent_start(self, title: str | None = None) -> dict:
        body = {"title": title} if title else {}
        return self._check(self.http.post("/v1/agent/conversations", json=body))

    def agent_send(self, conversation_id: str, text: str) -> dict:
        """Starts a run and returns at once (202). Follow it with agent_events."""
        return self._check(
            self.http.post(
                f"/v1/agent/conversations/{conversation_id}/messages", params={"wait": "false"}, json={"text": text}
            )
        )

    def agent_events(self, conversation_id: str, after: int = 0) -> list:
        """Every event after seq `after`, oldest first. Poll with the last seq you saw."""
        return self._check(self._get(f"/v1/agent/conversations/{conversation_id}/events", params={"after": after}))

    def agent_answer(self, conversation_id: str, run_id: str, approve: bool) -> dict:
        """Answers a waiting run and returns at once (202). Follow the rest of the run with agent_events."""
        return self._check(
            self.http.post(
                f"/v1/agent/conversations/{conversation_id}/runs/{run_id}/answer",
                params={"wait": "false"},
                json={"approve": approve},
            )
        )

    def agent_trace(self, conversation_id: str) -> list:
        """Each run in this conversation with its model and tool calls (including any job_id a tool started)."""
        return self._check(self._get(f"/v1/agent/conversations/{conversation_id}/trace"))

    def agent_outcomes(self, conversation_id: str) -> list:
        """Each video check (set_outcome) in this conversation, with its job id and revisions."""
        return self._check(self._get(f"/v1/agent/conversations/{conversation_id}/outcomes"))

    def wait_for_job(self, job_id: str, timeout_s: float = 120.0) -> dict:
        """Hold on the job until it ends or `timeout_s` passes; the server holds each request up to 25 s."""
        deadline = time.monotonic() + timeout_s
        while True:
            left = deadline - time.monotonic()
            job = self._check(
                self._get(f"/v1/jobs/{job_id}", params={"wait_s": max(0, min(25, int(left)))}, timeout=40)
            )
            if job["status"] in ("succeeded", "failed", "cancelled") or left <= 0:
                return job

    def job_events(
        self,
        job_id: str,
        *,
        last_event_id: str | None = None,
        timeout_s: float | None = None,
    ):
        """Stream Server-Sent Events from GET /v1/jobs/{job_id}/events until the job reaches a terminal state.

        Yields parsed event dicts (`event`, `job_id`, `status`, `stage`, `progress`, `detail`, and `id` when present).
        Heartbeat comments (`: ...`) are ignored. Pass `last_event_id` to resume via the `Last-Event-ID` header.
        """
        headers = {"Accept": "text/event-stream"}
        if last_event_id:
            headers["Last-Event-ID"] = last_event_id
        timeout = httpx.Timeout(connect=10.0, read=timeout_s, write=10.0, pool=10.0)

        def _flush(event_id: str | None, event_type: str | None, data_lines: list[str]) -> dict | None:
            if not data_lines:
                return None
            raw = "\n".join(data_lines)
            try:
                parsed = json.loads(raw)
                payload = parsed if isinstance(parsed, dict) else {"data": parsed}
            except ValueError:
                payload = {"data": raw}
            if event_id is not None and "id" not in payload:
                payload["id"] = event_id
            if event_type is not None and "event" not in payload:
                payload["event"] = event_type
            return payload

        with self.http.stream(
            "GET",
            f"/v1/jobs/{quote(str(job_id), safe='')}/events",
            headers=headers,
            timeout=timeout,
        ) as r:
            if r.is_error:
                r.read()
                self._check(r)
            event_id: str | None = None
            event_type: str | None = None
            data_lines: list[str] = []
            for line in r.iter_lines():
                if line == "":
                    item = _flush(event_id, event_type, data_lines)
                    event_id, event_type, data_lines = None, None, []
                    if item is not None:
                        yield item
                    continue
                if line.startswith(":"):
                    continue
                field, sep, value = line.partition(":")
                if not sep:
                    field, value = line, ""
                elif value.startswith(" "):
                    value = value[1:]
                if field == "id":
                    event_id = value
                elif field == "event":
                    event_type = value
                elif field == "data":
                    data_lines.append(value)
            trailing = _flush(event_id, event_type, data_lines)
            if trailing is not None:
                yield trailing

    def set_idempotency_key(self, idempotency_key: str | None) -> None:
        """Attach (or clear) a default Idempotency-Key header on POST requests that do not already send one."""
        self.idempotency_key = idempotency_key
        if not hasattr(self.http, "event_hooks"):
            return
        hooks = self.http.event_hooks.setdefault("request", [])
        hooks[:] = [h for h in hooks if not getattr(h, "_vs_idempotency_hook", False)]
        if not idempotency_key:
            return
        key = idempotency_key

        def _inject(request: httpx.Request) -> None:
            if request.method == "POST" and "Idempotency-Key" not in request.headers:
                request.headers["Idempotency-Key"] = key

        _inject._vs_idempotency_hook = True  # type: ignore[attr-defined]
        hooks.append(_inject)

    def studio_bytes(self, path: str, params: dict | None = None) -> bytes:
        """A studio GET whose answer is raw bytes (e.g. an editing-workflow preview PNG)."""
        r = self._get(path, params=params)
        if r.is_error:
            self._check(r)
        return r.content

    # ---------- full agent suite (agent_api, agent_cost_api, agent_memory_api, agent_schedule_api) ----------

    def agent_create_conversation(self, title: str | None = None, project_id: str | None = None) -> dict:
        body: dict = {}
        if title is not None:
            body["title"] = title
        if project_id is not None:
            body["project_id"] = project_id
        return self._check(self.http.post("/v1/agent/conversations", json=body))

    def agent_conversations(self, limit: int = 50) -> list:
        return self._check(self._get("/v1/agent/conversations", params={"limit": limit}))

    def agent_conversation(self, conversation_id: str) -> dict:
        cid = quote(conversation_id, safe="")
        return self._check(self._get(f"/v1/agent/conversations/{cid}"))

    def agent_send_message(self, conversation_id: str, text: str, *, wait: bool = False) -> dict:
        cid = quote(conversation_id, safe="")
        params = {"wait": "true" if wait else "false"}
        timeout = 300 if wait else 30
        return self._check(
            self.http.post(
                f"/v1/agent/conversations/{cid}/messages", params=params, json={"text": text}, timeout=timeout
            )
        )

    def agent_events_page(self, conversation_id: str, after: int = 0, limit: int = 200) -> list:
        cid = quote(conversation_id, safe="")
        return self._check(self._get(f"/v1/agent/conversations/{cid}/events", params={"after": after, "limit": limit}))

    def agent_runs(self, conversation_id: str, limit: int = 50) -> list:
        cid = quote(conversation_id, safe="")
        return self._check(self._get(f"/v1/agent/conversations/{cid}/runs", params={"limit": limit}))

    def agent_interrupt_run(self, conversation_id: str, run_id: str) -> dict:
        cid = quote(conversation_id, safe="")
        rid = quote(run_id, safe="")
        return self._check(self.http.post(f"/v1/agent/conversations/{cid}/runs/{rid}/interrupt"))

    def agent_interrupt(self, conversation_id: str, run_id: str) -> dict:
        return self.agent_interrupt_run(conversation_id, run_id)

    def agent_steer_run(self, conversation_id: str, run_id: str, text: str) -> dict:
        cid = quote(conversation_id, safe="")
        rid = quote(run_id, safe="")
        return self._check(self.http.post(f"/v1/agent/conversations/{cid}/runs/{rid}/steer", json={"text": text}))

    def agent_steer(self, conversation_id: str, run_id: str, text: str) -> dict:
        return self.agent_steer_run(conversation_id, run_id, text)

    def agent_answer_run(self, conversation_id: str, run_id: str, approve: bool, *, wait: bool = False) -> dict:
        cid = quote(conversation_id, safe="")
        rid = quote(run_id, safe="")
        params = {"wait": "true" if wait else "false"}
        timeout = 300 if wait else 30
        return self._check(
            self.http.post(
                f"/v1/agent/conversations/{cid}/runs/{rid}/answer",
                params=params,
                json={"approve": approve},
                timeout=timeout,
            )
        )

    def agent_actions(self, conversation_id: str, run_id: str | None = None, limit: int = 100) -> list:
        cid = quote(conversation_id, safe="")
        params: dict = {"limit": limit}
        if run_id is not None:
            params["run_id"] = run_id
        return self._check(self._get(f"/v1/agent/conversations/{cid}/actions", params=params))

    def agent_outcomes_list(self, conversation_id: str, limit: int = 50) -> list:
        cid = quote(conversation_id, safe="")
        return self._check(self._get(f"/v1/agent/conversations/{cid}/outcomes", params={"limit": limit}))

    def agent_outcomes_page(self, conversation_id: str, limit: int = 50) -> list:
        return self.agent_outcomes_list(conversation_id, limit=limit)

    def agent_cancel_outcome(self, conversation_id: str, outcome_id: str) -> dict:
        cid = quote(conversation_id, safe="")
        oid = quote(outcome_id, safe="")
        return self._check(self.http.post(f"/v1/agent/conversations/{cid}/outcomes/{oid}/cancel"))

    def agent_set_grants(self, conversation_id: str, tools: list[str]) -> dict:
        cid = quote(conversation_id, safe="")
        return self._check(self.http.put(f"/v1/agent/conversations/{cid}/grants", json={"tools": tools}))

    def agent_set_tool_modes(self, conversation_id: str, modes: dict[str, str]) -> dict:
        cid = quote(conversation_id, safe="")
        return self._check(self.http.put(f"/v1/agent/conversations/{cid}/tool-modes", json={"modes": modes}))

    def agent_tools(self, conversation_id: str | None = None) -> list:
        params = {"conversation_id": conversation_id} if conversation_id is not None else None
        return self._check(self._get("/v1/agent/tools", params=params))

    def agent_costs(self, month: str | None = None) -> dict:
        params = {"month": month} if month is not None else None
        return self._check(self._get("/v1/agent/costs", params=params))

    def agent_trace_list(self, conversation_id: str, limit: int = 20) -> list:
        cid = quote(conversation_id, safe="")
        return self._check(self._get(f"/v1/agent/conversations/{cid}/trace", params={"limit": limit}))

    def agent_trace_page(self, conversation_id: str, limit: int = 20) -> list:
        return self.agent_trace_list(conversation_id, limit=limit)

    def agent_memory_list(self) -> list:
        return self._check(self._get("/v1/agent/memory"))

    def agent_memory(self) -> list:
        return self.agent_memory_list()

    def agent_memory_add(self, text: str) -> dict:
        return self._check(self.http.post("/v1/agent/memory", json={"text": text}))

    def agent_add_memory(self, text: str) -> dict:
        return self.agent_memory_add(text)

    def agent_memory_delete(self, note_id: str) -> dict:
        nid = quote(note_id, safe="")
        return self._check(self.http.delete(f"/v1/agent/memory/{nid}"))

    def agent_delete_memory(self, note_id: str) -> dict:
        return self.agent_memory_delete(note_id)

    def agent_schedule_create(self, body: dict) -> dict:
        return self._check(self.http.post("/v1/agent/schedules", json=body))

    def agent_create_schedule(self, body: dict) -> dict:
        return self.agent_schedule_create(body)

    def agent_schedules(self, limit: int = 50) -> list:
        return self._check(self._get("/v1/agent/schedules", params={"limit": limit}))

    def agent_schedule(self, schedule_id: str) -> dict:
        sid = quote(schedule_id, safe="")
        return self._check(self._get(f"/v1/agent/schedules/{sid}"))

    def agent_schedule_action(self, schedule_id: str, action: str) -> dict:
        sid = quote(schedule_id, safe="")
        return self._check(self.http.post(f"/v1/agent/schedules/{sid}/{action}"))

    def agent_schedule_pause(self, schedule_id: str) -> dict:
        return self.agent_schedule_action(schedule_id, "pause")

    def agent_schedule_resume(self, schedule_id: str) -> dict:
        return self.agent_schedule_action(schedule_id, "resume")

    def agent_schedule_cancel(self, schedule_id: str) -> dict:
        return self.agent_schedule_action(schedule_id, "cancel")

    def agent_schedule_occurrences(self, schedule_id: str, limit: int = 50) -> list:
        sid = quote(schedule_id, safe="")
        return self._check(self._get(f"/v1/agent/schedules/{sid}/occurrences", params={"limit": limit}))

    def agent_alerts(self, unread: bool = False, limit: int = 50) -> list:
        return self._check(self._get("/v1/agent/alerts", params={"unread": str(unread).lower(), "limit": limit}))

    def agent_alert_read(self, alert_id: str) -> dict:
        aid = quote(alert_id, safe="")
        return self._check(self.http.post(f"/v1/agent/alerts/{aid}/read"))

    def agent_read_alert(self, alert_id: str) -> dict:
        return self.agent_alert_read(alert_id)

    # ---------- core extra parity (presets, scripts, translations, voicebox, billing, estimate) & mcp parity ----------

    def preset(self, preset_id: str) -> dict:
        return self._check(self._get(f"/v1/presets/{quote(preset_id, safe='')}"))

    def update_preset(self, preset_id: str, *, name: str | None = None, config: dict | None = None) -> dict:
        body = {k: v for k, v in (("name", name), ("config", config)) if v is not None}
        return self._check(self.http.patch(f"/v1/presets/{quote(preset_id, safe='')}", json=body))

    def create_script(self, topic: str, script: str | None = None) -> dict:
        body = {"topic": topic, **({"script": script} if script is not None else {})}
        return self._check(self.http.post("/v1/scripts", json=body, timeout=120))

    def write_script(self, topic: str, script: str | None = None) -> dict:
        return self.create_script(topic, script=script)

    def translate_job(
        self,
        job_id: str,
        language: str,
        captions: list[str] | None = None,
        hook: str | None = None,
    ) -> dict:
        body: dict = {"language": language}
        if captions is not None:
            body["captions"] = captions
        if hook is not None:
            body["hook"] = hook
        return self._check(self.http.post(f"/v1/jobs/{quote(job_id, safe='')}/translations", json=body, timeout=120))

    def voicebox(self) -> dict:
        return self._check(self._get("/v1/integrations/voicebox"))

    def set_voicebox(self, base_url: str, *, token: str | None = None, clear_token: bool = False) -> dict:
        body: dict = {"base_url": base_url}
        if clear_token:
            body["token"] = ""
        elif token is not None:
            body["token"] = token
        return self._check(self.http.put("/v1/integrations/voicebox", json=body))

    def delete_voicebox(self) -> None:
        r = self.http.delete("/v1/integrations/voicebox")
        if r.is_error:
            self._check(r)

    def test_voicebox(self) -> dict:
        return self._check(self.http.post("/v1/integrations/voicebox/test", timeout=60))

    def billing_checkout(
        self,
        plan: str,
        *,
        success_path: str | None = None,
        cancel_path: str | None = None,
    ) -> dict:
        body: dict = {"plan": plan}
        if success_path is not None:
            body["success_path"] = success_path
        if cancel_path is not None:
            body["cancel_path"] = cancel_path
        return self._check(self.http.post("/v1/billing/checkout", json=body))

    def billing_portal(self) -> dict:
        return self._check(self.http.post("/v1/billing/portal"))

    def estimate_job(
        self,
        topic: str | None = None,
        template: str = "bold",
        script: str | None = None,
        voice: str | None = None,
        speed: float | None = None,
        transition: str | None = None,
        effects: bool | None = None,
        voiceover_upload_id: str | None = None,
        source_upload_id: str | None = None,
        captions: dict | None = None,
        caption_style: str | None = None,
        caption_font: str | None = None,
        caption_emoji: bool | None = None,
        visuals: str | None = None,
        visual_style: str | None = None,
        quality_tier: str | None = None,
        channel_id: str | None = None,
        webhook_url: str | None = None,
        preset_id: str | None = None,
        brand_kit_id: str | None = None,
    ) -> dict:
        """Dry-run validation and quota/duration/cost estimate via POST /v1/jobs/estimate."""
        options = {
            "topic": topic,
            "visuals": visuals,
            "visual_style": visual_style,
            "quality_tier": quality_tier,
            "script": script,
            "voice": voice,
            "speed": speed,
            "transition": transition,
            "effects": effects,
            "voiceover_upload_id": voiceover_upload_id,
            "source_upload_id": source_upload_id,
            "captions": captions,
            "caption_style": caption_style,
            "caption_font": caption_font,
            "caption_emoji": caption_emoji,
            "channel_id": channel_id,
            "webhook_url": webhook_url,
            "preset_id": preset_id,
            "brand_kit_id": brand_kit_id,
        }
        body = {k: v for k, v in options.items() if v is not None}
        if source_upload_id is None and not ((preset_id or brand_kit_id or channel_id) and template == "bold"):
            body["template"] = template
        return self._check(self.http.post("/v1/jobs/estimate", json=body))

    # ---------- creative elements, uploads resume/direct PUT, and descript API ----------

    def upload_creative_element(self, manifest: dict) -> dict:
        """Publish an immutable creative element revision (POST /v1/creative/elements)."""
        return self._check(self.http.post("/v1/creative/elements", json=manifest))

    def save_creative_element(self, manifest: dict) -> dict:
        """Publish an immutable creative element revision (POST /v1/creative/elements)."""
        return self.upload_creative_element(manifest)

    def resolve_creative_element(
        self,
        library_id: str,
        design_id: str,
        revision: int,
        body_or_sha256: dict | str | None = None,
        values: dict | None = None,
        *,
        sha256: str | None = None,
        body: dict | None = None,
    ) -> dict:
        """Resolve a saved creative element revision with optional overrides.

        Accepts either `(library_id, design_id, revision, body_dict)` or
        `(library_id, design_id, revision, sha256, values=...)`.
        """
        path = "/".join(quote(str(part), safe="") for part in (library_id, design_id, revision))
        if body is not None:
            payload = body
        elif isinstance(body_or_sha256, dict):
            payload = body_or_sha256
        else:
            digest = sha256 if sha256 is not None else body_or_sha256
            payload = {"sha256": digest}
            if values is not None:
                payload["values"] = values
        return self._check(self.http.post(f"/v1/creative/elements/{path}/resolve", json=payload))

    def get_upload(self, upload_id: str) -> dict:
        """Read one upload's state, including received_bytes for resuming (GET /v1/uploads/{id})."""
        return self._check(self._get(f"/v1/uploads/{quote(upload_id, safe='')}"))

    def resume_upload(self, upload_id: str, path: Path, on_progress=lambda sent, total: None) -> dict:
        """Resume an existing chunked upload from the server's received_bytes offset, then complete it."""
        total = path.stat().st_size
        up = self.get_upload(upload_id)
        if up.get("size_bytes") != total:
            raise ClientError(
                f"file size ({total} bytes) does not match upload {upload_id} ({up.get('size_bytes')} bytes)"
            )
        if up.get("status") == "ready":
            on_progress(total, total)
            return up
        offset = int(up.get("received_bytes") or 0)
        chunk_size = int(up.get("chunk_size") or (4 * 1024 * 1024))
        on_progress(offset, total)
        failures = 0
        encoded_id = quote(upload_id, safe="")
        with path.open("rb") as f:
            while offset < total:
                f.seek(offset)
                chunk = f.read(chunk_size)
                try:
                    r = self.http.patch(
                        f"/v1/uploads/{encoded_id}",
                        content=chunk,
                        headers={"Upload-Offset": str(offset)},
                        timeout=120,
                    )
                except httpx.TransportError:
                    failures += 1
                    if failures > 5:
                        raise
                    time.sleep(min(10, 2**failures))
                    offset = int(self.get_upload(upload_id)["received_bytes"])
                    continue
                if r.status_code == 409 and r.headers.get("Upload-Offset", "").isdigit():
                    offset = int(r.headers["Upload-Offset"])
                    continue
                offset = int(self._check(r)["received_bytes"])
                on_progress(offset, total)
        return self._check(self.http.post(f"/v1/uploads/{encoded_id}/complete", timeout=300))

    def put_direct_upload(
        self,
        upload_url: str,
        path: Path,
        *,
        retries: int = 5,
        on_progress=lambda sent, total: None,
        sleep=time.sleep,
    ) -> dict:
        """Stream a file to a signed direct PUT URL (import-uploads or drive-media/uploads) with retries.

        Signed PUT URLs carry their own signature query parameter; never send the tenant Bearer API key.
        """
        total = path.stat().st_size
        retryable_statuses = {408, 429, 500, 502, 503, 504}
        last_exc: Exception | None = None
        for attempt in range(max(0, retries) + 1):
            sent = 0

            def _chunks():
                nonlocal sent
                sent = 0
                with path.open("rb") as fh:
                    while True:
                        chunk = fh.read(1024 * 1024)
                        if not chunk:
                            break
                        sent += len(chunk)
                        on_progress(sent, total)
                        yield chunk

            req = self.http.build_request(
                "PUT",
                upload_url,
                content=_chunks(),
                headers={
                    "Content-Type": "application/octet-stream",
                    "Content-Length": str(total),
                },
                timeout=600,
            )
            req.headers.pop("authorization", None)
            try:
                r = self.http.send(req)
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt >= retries:
                    raise ClientError(f"direct PUT failed after {attempt + 1} attempts: {exc}") from exc
                sleep(min(10.0, float(2**attempt)))
                continue

            if not r.is_error:
                return {
                    "ok": True,
                    "status": r.status_code,
                    "filename": path.name,
                    "size_bytes": total,
                    "attempts": attempt + 1,
                }

            detail_lower = r.text.lower()
            transient_409 = r.status_code == 409 and any(
                token in detail_lower for token in ("interrupted", "another put", "retry")
            )
            if (r.status_code in retryable_statuses or transient_409) and attempt < retries:
                retry_hdr = r.headers.get("Retry-After")
                delay = (
                    float(retry_hdr)
                    if retry_hdr and retry_hdr.replace(".", "", 1).isdigit()
                    else min(10.0, float(2**attempt))
                )
                sleep(delay)
                continue
            self._check_descript(r)
        raise ClientError(f"direct PUT failed: {last_exc}")

    def _check_descript(self, r: httpx.Response):
        """Parse Descript-style error bodies ({error, message}) as well as standard FastAPI ({detail})."""
        if r.is_error:
            code = None
            try:
                body = r.json()
                if isinstance(body, dict):
                    code = body.get("error") or body.get("code")
                    detail = body.get("message") or body.get("detail") or body
                    if isinstance(detail, dict):
                        code = code or detail.get("code")
                        detail = detail.get("message") or detail.get("detail") or detail
                else:
                    detail = body
            except ValueError:
                detail = r.text[:200]
            retry = r.headers.get("Retry-After")
            request_id = r.headers.get("X-Request-Id") or (body.get("request_id") if isinstance(body, dict) else None)
            raise ClientError(
                f"HTTP {r.status_code}: {detail}",
                status=r.status_code,
                retry_after=float(retry) if retry and retry.replace(".", "", 1).isdigit() else None,
                code=code if isinstance(code, str) else None,
                request_id=request_id if isinstance(request_id, str) else None,
            )
        if r.status_code == 204 or not r.content:
            return None
        return r.json()

    def _descript_download(
        self, path: str, dest: Path, *, params: dict | None = None, authenticated: bool = True
    ) -> dict:
        req = self.http.build_request("GET", path, params=params, timeout=300)
        if not authenticated:
            req.headers.pop("authorization", None)
        r = self.http.send(req)
        if r.is_error:
            self._check_descript(r)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(r.content)
        return {
            "path": str(dest),
            "bytes": len(r.content),
            "content_type": r.headers.get("content-type", ""),
        }

    def descript_status(self) -> dict:
        return self._check_descript(self._get("/v1/descript/status"))

    def descript_projects(
        self,
        *,
        name: str | None = None,
        folder_path: str | None = None,
        created_after: str | None = None,
        created_before: str | None = None,
        updated_after: str | None = None,
        updated_before: str | None = None,
        sort: str | None = None,
        direction: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> dict:
        raw = {
            "name": name,
            "folder_path": folder_path,
            "created_after": created_after,
            "created_before": created_before,
            "updated_after": updated_after,
            "updated_before": updated_before,
            "sort": sort,
            "direction": direction,
            "cursor": cursor,
            "limit": limit,
        }
        params = {k: v for k, v in raw.items() if v is not None}
        return self._check_descript(self._get("/v1/descript/projects", params=params))

    def descript_project(self, project_id: str) -> dict:
        return self._check_descript(self._get(f"/v1/descript/projects/{quote(project_id, safe='')}"))

    def descript_search(
        self,
        query: str,
        *,
        types: list[str] | None = None,
        match: list[str] | None = None,
        updated_after: str | None = None,
        updated_before: str | None = None,
        sort: str | None = None,
        limit: int | None = None,
    ) -> dict:
        params: list[tuple[str, str | int]] = [("query", query)]
        for item in types or []:
            params.append(("type", item))
        for item in match or []:
            params.append(("match", item))
        if updated_after is not None:
            params.append(("updated_after", updated_after))
        if updated_before is not None:
            params.append(("updated_before", updated_before))
        if sort is not None:
            params.append(("sort", sort))
        if limit is not None:
            params.append(("limit", limit))
        return self._check_descript(self._get("/v1/descript/search", params=params))

    def descript_jobs(
        self,
        *,
        project_id: str | None = None,
        job_type: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
        created_after: str | None = None,
        created_before: str | None = None,
    ) -> dict:
        raw = {
            "project_id": project_id,
            "type": job_type,
            "cursor": cursor,
            "limit": limit,
            "created_after": created_after,
            "created_before": created_before,
        }
        params = {k: v for k, v in raw.items() if v is not None}
        return self._check_descript(self._get("/v1/descript/jobs", params=params))

    def descript_job(self, job_id: str) -> dict:
        return self._check_descript(self._get(f"/v1/descript/jobs/{quote(job_id, safe='')}"))

    def descript_cancel_job(self, job_id: str) -> None:
        r = self.http.delete(f"/v1/descript/jobs/{quote(job_id, safe='')}")
        self._check_descript(r)

    def descript_import_project_media(self, body: dict, *, idempotency_key: str | None = None) -> dict:
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else {}
        return self._check_descript(
            self.http.post("/v1/descript/jobs/import/project_media", json=body, headers=headers)
        )

    def descript_import_drive_media(self, body: dict, *, rights: str, idempotency_key: str | None = None) -> dict:
        headers = {"X-Studio-Media-Rights": rights}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        return self._check_descript(self.http.post("/v1/descript/jobs/import/drive_media", json=body, headers=headers))

    def descript_drive_folder(self, folder_id: str) -> dict:
        return self._check_descript(self._get(f"/v1/studio/drive-media/folders/{quote(folder_id, safe='')}"))

    def descript_drive_import_assets(self, job_id: str) -> list:
        return self._check_descript(self._get(f"/v1/studio/drive-media/imports/{quote(job_id, safe='')}/assets"))

    def descript_drive_asset(self, asset_id: str) -> dict:
        return self._check_descript(self._get(f"/v1/studio/drive-media/assets/{quote(asset_id, safe='')}"))

    def descript_drive_asset_download(self, asset_id: str, dest: Path) -> dict:
        return self._descript_download(
            f"/v1/studio/drive-media/assets/{quote(asset_id, safe='')}/content", dest, authenticated=True
        )

    def descript_agent_models(self) -> dict:
        return self._check_descript(self._get("/v1/descript/agent/models"))

    def descript_agent_job(self, body: dict, *, idempotency_key: str | None = None) -> dict:
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else {}
        return self._check_descript(self.http.post("/v1/descript/jobs/agent", json=body, headers=headers))

    def descript_export_transcript(self, body: dict) -> tuple[bytes, str, str | None]:
        r = self.http.post("/v1/descript/export/transcript", json=body, timeout=120)
        if r.is_error:
            self._check_descript(r)
        return r.content, r.headers.get("content-type", ""), r.headers.get("x-composition-id")

    def descript_publish(self, body: dict, *, idempotency_key: str | None = None) -> dict:
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else {}
        return self._check_descript(self.http.post("/v1/descript/jobs/publish", json=body, headers=headers))

    def descript_private_publish(self, project_id: str, render_job_id: str) -> dict:
        return self._check_descript(
            self.http.post(
                f"/v1/studio/projects/{quote(project_id, safe='')}/private-publications",
                json={"render_job_id": render_job_id},
            )
        )

    def descript_published_project(self, slug: str) -> dict:
        r = self._get(f"/v1/descript/published_projects/{quote(slug, safe='')}")
        data = self._check_descript(r)
        if isinstance(data, dict) and (rev := r.headers.get("x-studio-playback-revision")):
            data["playback_revision"] = rev
        return data

    def descript_shared_project(self, slug: str) -> dict:
        req = self.http.build_request("GET", f"/v1/studio/shared/{quote(slug, safe='')}")
        req.headers.pop("authorization", None)
        r = self.http.send(req)
        data = self._check_descript(r)
        if isinstance(data, dict) and (rev := r.headers.get("x-studio-playback-revision")):
            data["playback_revision"] = rev
        return data

    def descript_published_download(
        self, slug: str, token: str, dest: Path, *, shared: bool = False, captions: bool = False
    ) -> dict:
        scope = "shared" if shared else "published"
        params = {"captions": "true"} if captions else None
        return self._descript_download(
            f"/v1/studio/{scope}/{quote(slug, safe='')}/media/{quote(token, safe='')}",
            dest,
            params=params,
            authenticated=not shared,
        )

    def descript_published_playback(
        self, slug: str, revision: str, dest: Path, *, shared: bool = False, captions: bool = False
    ) -> dict:
        scope = "shared" if shared else "published"
        params = {"captions": "true"} if captions else None
        return self._descript_download(
            f"/v1/studio/{scope}/{quote(slug, safe='')}/playback/{quote(revision, safe='')}",
            dest,
            params=params,
            authenticated=not shared,
        )

    def descript_handoff_issue(self, body: dict) -> dict:
        return self._check_descript(self.http.post("/v1/descript/edit_in_descript/schema", json=body))

    def descript_handoff_preview(self, nonce: str) -> dict:
        return self._check_descript(self.http.post("/v1/studio/partner-handoffs/preview", json={"nonce": nonce}))

    def descript_handoff_redeem(self, nonce: str, drive_id: str, folder: str = "/") -> dict:
        return self._check_descript(
            self.http.post(
                "/v1/studio/partner-handoffs/import",
                json={"nonce": nonce, "drive_id": drive_id, "folder": folder},
            )
        )

    # ---------- fish agent, research & graphql (cli_misc_api.py) ----------

    def fish_agent_status(self) -> dict:
        """Return the Fish Audio Voice Agent API configuration and supported Studio actions."""
        return self._check(self._get("/v1/fish-agent/status"))

    def fish_agent_session(self, *, client_timezone: str | None = None, agent_id: str | None = None) -> dict:
        """Mint a LiveKit WebRTC voice session token via POST /v1/fish-agent/session."""
        body = {k: v for k, v in (("client_timezone", client_timezone), ("agent_id", agent_id)) if v is not None}
        return self._check(self.http.post("/v1/fish-agent/session", json=body))

    def fish_agent_action(self, action: str, arguments: dict | str | None = None, *, confirm: bool = False) -> dict:
        """Dispatch a Studio action through POST /v1/fish-agent/action."""
        body: dict = {"action": action, "confirm": confirm}
        if arguments is not None:
            body["arguments"] = arguments
        return self._check(self.http.post("/v1/fish-agent/action", json=body, timeout=120))

    def research(self, topic: str, mode: str = "auto") -> dict:
        """Research a video topic or medical subject via POST /v1/research."""
        return self._check(self.http.post("/v1/research", json={"topic": topic, "mode": mode}, timeout=120))

    def _fish_webhook_post(
        self, path: str, payload: dict, *, signature: str | None = None, webhook_secret: str | None = None
    ) -> dict:
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if signature:
            headers["X-Fish-Webhook-Signature"] = signature
        elif webhook_secret:
            import hashlib
            import hmac

            ts = int(time.time())
            digest = hmac.new(
                webhook_secret.encode("utf-8"),
                f"{ts}.".encode("ascii") + raw,
                hashlib.sha256,
            ).hexdigest()
            headers["X-Fish-Webhook-Signature"] = f"t={ts},v1={digest}"
        return self._check(self.http.post(path, content=raw, headers=headers))

    def fish_agent_webhook_inbound(
        self, payload: dict, *, signature: str | None = None, webhook_secret: str | None = None
    ) -> dict:
        """Send a call.inbound webhook payload to POST /v1/fish-agent/webhooks/inbound."""
        return self._fish_webhook_post(
            "/v1/fish-agent/webhooks/inbound", payload, signature=signature, webhook_secret=webhook_secret
        )

    def fish_agent_webhook_events(
        self, payload: dict, *, signature: str | None = None, webhook_secret: str | None = None
    ) -> dict:
        """Send a post-call webhook event to POST /v1/fish-agent/webhooks/events."""
        return self._fish_webhook_post(
            "/v1/fish-agent/webhooks/events", payload, signature=signature, webhook_secret=webhook_secret
        )

    def fish_agent_preview_page(self) -> dict:
        """Fetch GET /fish-agent/preview and return metadata alongside the HTML document."""
        r = self._get("/fish-agent/preview")
        if r.is_error:
            self._check(r)
        import re

        html = r.text
        auto_m = re.search(r'data-auto-connected="([^"]*)"', html)
        csrf_m = re.search(r'data-preview-csrf="([^"]*)"', html)
        return {
            "status_code": r.status_code,
            "content_type": r.headers.get("content-type", ""),
            "auto_connected": (auto_m.group(1) == "true") if auto_m else False,
            "csrf_token": csrf_m.group(1) if csrf_m and csrf_m.group(1) else None,
            "cookie": r.headers.get("set-cookie"),
            "html": html,
        }

    def fish_agent_preview_session(
        self,
        *,
        client_timezone: str | None = None,
        agent_id: str | None = None,
        csrf_token: str | None = None,
        cookie: str | None = None,
    ) -> dict:
        """Mint a preview voice session via POST /fish-agent/preview/session."""
        body = {k: v for k, v in (("client_timezone", client_timezone), ("agent_id", agent_id)) if v is not None}
        headers: dict[str, str] = {}
        if csrf_token:
            headers["X-Preview-CSRF"] = csrf_token
        if cookie:
            headers["Cookie"] = cookie
        return self._check(self.http.post("/fish-agent/preview/session", json=body, headers=headers))

    def fish_agent_preview_feed(self, *, csrf_token: str | None = None, cookie: str | None = None) -> dict:
        """Fetch the preview jobs & drafts feed via GET /fish-agent/preview/feed."""
        headers: dict[str, str] = {}
        if csrf_token:
            headers["X-Preview-CSRF"] = csrf_token
        if cookie:
            headers["Cookie"] = cookie
        return self._check(self._get("/fish-agent/preview/feed", headers=headers))

    def graphql(self, query: str, variables: dict | None = None, operation_name: str | None = None) -> dict:
        """Execute a GraphQL query or mutation via POST /v1/graphql."""
        body: dict = {"query": query}
        if variables is not None:
            body["variables"] = variables
        if operation_name is not None:
            body["operationName"] = operation_name
        return self._check(self.http.post("/v1/graphql", json=body))

    # ---------- style bibles & film director workflow ----------

    def style_bibles(self) -> list:
        return self._check(self._get("/v1/style-bibles"))

    def active_style_bible(self) -> dict:
        return self._check(self._get("/v1/style-bibles/active"))

    def style_bible(self, bible_ref: str, *, version: int | None = None) -> dict:
        params = {"version": version} if version is not None else None
        return self._check(self._get(f"/v1/style-bibles/{quote(bible_ref, safe='')}", params=params))

    def create_style_bible(
        self,
        name: str,
        *,
        style_id: str | None = None,
        config: dict | None = None,
        activate: bool = False,
    ) -> dict:
        body: dict = {"name": name, "config": config or {}, "activate": activate}
        if style_id is not None:
            body["style_id"] = style_id
        return self._check(self.http.post("/v1/style-bibles", json=body))

    def edit_style_bible(
        self,
        bible_ref: str,
        *,
        name: str | None = None,
        config: dict | None = None,
        replace: bool = False,
        rewrite_for_style: str | None = None,
    ) -> dict:
        body: dict = {"config": config or {}, "replace": replace}
        if name is not None:
            body["name"] = name
        if rewrite_for_style is not None:
            body["rewrite_for_style"] = rewrite_for_style
        return self._check(self.http.patch(f"/v1/style-bibles/{quote(bible_ref, safe='')}", json=body))

    def use_style_bible(self, bible_ref: str) -> dict:
        return self._check(self.http.post(f"/v1/style-bibles/{quote(bible_ref, safe='')}/use"))

    def delete_style_bible(self, bible_ref: str) -> dict:
        return self._check(self.http.delete(f"/v1/style-bibles/{quote(bible_ref, safe='')}"))

    def film_styles(self) -> list:
        return self._check(self._get("/v1/films/styles"))

    def film_style_test(
        self,
        styles: list[str],
        *,
        duration_s: float = 10.0,
        title: str = "STYLE TEST",
        style_bible_id: str | None = None,
    ) -> dict:
        body: dict = {"styles": styles, "duration_s": duration_s, "title": title}
        if style_bible_id is not None:
            body["style_bible_id"] = style_bible_id
        return self._check(self.http.post("/v1/films/style-test", json=body))

    def film_ideas(
        self,
        *,
        reference_image_b64: str | None = None,
        topic_hint: str = "",
        style_bible_id: str | None = None,
        count: int = 10,
    ) -> dict:
        body: dict = {"topic_hint": topic_hint, "count": count}
        if reference_image_b64 is not None:
            body["reference_image_b64"] = reference_image_b64
        if style_bible_id is not None:
            body["style_bible_id"] = style_bible_id
        return self._check(self.http.post("/v1/films/ideas", json=body))

    def films(self, limit: int = 50) -> list:
        return self._check(self._get("/v1/films", params={"limit": limit}))

    def film(self, film_id: str) -> dict:
        return self._check(self._get(f"/v1/films/{quote(film_id, safe='')}"))

    def film_plan(
        self,
        idea: str,
        *,
        title: str | None = None,
        style_id: str | None = None,
        style_bible_id: str | None = None,
        duration_s: int | None = None,
        scenes: list[dict] | None = None,
    ) -> dict:
        body: dict = {"idea": idea}
        if title is not None:
            body["title"] = title
        if style_id is not None:
            body["style_id"] = style_id
        if style_bible_id is not None:
            body["style_bible_id"] = style_bible_id
        if duration_s is not None:
            body["duration_s"] = duration_s
        if scenes is not None:
            body["scenes"] = scenes
        return self._check(self.http.post("/v1/films/plan", json=body))

    def film_approve(self, film_id: str) -> dict:
        return self._check(self.http.post(f"/v1/films/{quote(film_id, safe='')}/approve"))

    def film_revise(self, film_id: str, notes: str) -> dict:
        return self._check(self.http.post(f"/v1/films/{quote(film_id, safe='')}/revise", json={"notes": notes}))

    def film_render(self, film_id: str, *, skip_frame_gate: bool = False, shot_id: str | None = None) -> dict:
        body: dict = {"skip_frame_gate": skip_frame_gate}
        if shot_id is not None:
            body["shot_id"] = shot_id
        return self._check(self.http.post(f"/v1/films/{quote(film_id, safe='')}/render", json=body))

    def film_fix(
        self,
        film_id: str,
        notes: str,
        *,
        auto_render: bool = True,
        skip_frame_gate: bool = True,
    ) -> dict:
        body = {"notes": notes, "auto_render": auto_render, "skip_frame_gate": skip_frame_gate}
        return self._check(self.http.post(f"/v1/films/{quote(film_id, safe='')}/fix", json=body))

    def film_export(self, film_id: str, *, fmt: str = "mp4", quality: str = "high") -> dict:
        return self._check(
            self.http.post(f"/v1/films/{quote(film_id, safe='')}/export", json={"format": fmt, "quality": quality})
        )

    def film_thumbnails(self, film_id: str, *, concepts: list[dict] | None = None, offline: bool = False) -> dict:
        body: dict = {"offline": offline}
        if concepts is not None:
            body["concepts"] = concepts
        return self._check(self.http.post(f"/v1/films/{quote(film_id, safe='')}/thumbnails", json=body))

    def film_titles(self, film_id: str) -> dict:
        return self._check(self.http.post(f"/v1/films/{quote(film_id, safe='')}/titles"))

    def film_shot_preview(
        self,
        *,
        film_id: str | None = None,
        shot_id: str = "shot_1",
        style_id: str | None = None,
        style_bible_id: str | None = None,
        scene: dict | None = None,
        scene_index: int = 0,
    ) -> dict:
        body: dict = {"shot_id": shot_id, "scene_index": scene_index}
        if film_id is not None:
            body["film_id"] = film_id
        if style_id is not None:
            body["style_id"] = style_id
        if style_bible_id is not None:
            body["style_bible_id"] = style_bible_id
        if scene is not None:
            body["scene"] = scene
        return self._check(self.http.post("/v1/films/shots/preview", json=body))

    def film_shot_gate(self, gate_id: str) -> dict:
        return self._check(self._get(f"/v1/films/shots/{quote(gate_id, safe='')}"))

    def film_shot_approve(self, gate_id: str, notes: str = "") -> dict:
        return self._check(self.http.post(f"/v1/films/shots/{quote(gate_id, safe='')}/approve", json={"notes": notes}))

    def film_shot_reject(self, gate_id: str, notes: str = "") -> dict:
        return self._check(self.http.post(f"/v1/films/shots/{quote(gate_id, safe='')}/reject", json={"notes": notes}))

    def film_shot_render(
        self,
        gate_id: str,
        *,
        skip_frame_gate: bool = False,
        scene: dict | None = None,
        style_id: str | None = None,
    ) -> dict:
        body: dict = {"skip_frame_gate": skip_frame_gate}
        if scene is not None:
            body["scene"] = scene
        if style_id is not None:
            body["style_id"] = style_id
        return self._check(self.http.post(f"/v1/films/shots/{quote(gate_id, safe='')}/render", json=body))

    # ---------- media tools (/v1/tools) ----------

    def tools_list(self, category: str | None = None) -> list[dict]:
        """List registered single-purpose media tools and their parameter schemas."""
        params = {"category": category} if category else None
        return self._check(self._get("/v1/tools", params=params))

    def tool_info(self, name: str) -> dict:
        """Return metadata, accepted inputs, availability, and parameter schema for one tool."""
        return self._check(self._get(f"/v1/tools/{quote(name, safe='')}"))

    def run_tool(
        self,
        name: str,
        inputs: dict[str, str],
        params: dict | None = None,
        *,
        idempotency_key: str | None = None,
        consent_attestation: dict | None = None,
        rights_attestation: str | None = None,
    ) -> dict:
        """Queue an asynchronous run of a media tool via POST /v1/tools/{name}/runs."""
        body: dict = {"inputs": inputs, "params": params or {}}
        if consent_attestation is not None:
            body["consent_attestation"] = consent_attestation
        if rights_attestation is not None:
            body["rights_attestation"] = rights_attestation
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        return self._check(self.http.post(f"/v1/tools/{quote(name, safe='')}/runs", json=body, headers=headers))

    # ---------- 3D modeling (Sculta) ----------

    def model3d_status(self) -> dict:
        return self._check(self._get("/v1/model3d/status"))

    def model3d_eval(
        self,
        pipe_source: str,
        *,
        outputs: list[str] | None = None,
        strict: bool = True,
        critique: bool = False,
        scene: bool = False,
        view: str = "quad",
        size: int = 512,
        unit: str = "m",
        timeout_s: float = 30.0,
    ) -> dict:
        body = {
            "pipe_source": pipe_source,
            "outputs": ["glb", "png", "svg"] if outputs is None else list(outputs),
            "strict": strict,
            "critique": critique,
            "scene": scene,
            "view": view,
            "size": size,
            "unit": unit,
            "timeout_s": timeout_s,
        }
        return self._check(self.http.post("/v1/model3d/eval", json=body, timeout=max(timeout_s + 15.0, 30.0)))

    def model3d_shot(
        self,
        glb_bytes: bytes,
        *,
        move: str = "turntable",
        lighting: str = "studio",
        seconds: float = 6.0,
        width: int = 1080,
        height: int = 1080,
        fps: int = 30,
        background: str = "#0f141e",
        timeout_s: float = 180.0,
    ) -> dict:
        import base64

        body = {
            "glb_b64": base64.b64encode(glb_bytes).decode("ascii"),
            "move": move,
            "lighting": lighting,
            "seconds": seconds,
            "width": width,
            "height": height,
            "fps": fps,
            "background": background,
            "timeout_s": timeout_s,
        }
        return self._check(self.http.post("/v1/model3d/shot", json=body, timeout=max(timeout_s + 30.0, 60.0)))

    # ---------- localization, subtitles, glossaries, dubbing ----------

    def localize_languages(self) -> dict:
        return self._check(self._get("/v1/localize/languages"))

    def translate_job_localized(
        self,
        job_id: str,
        language: str,
        *,
        captions: list[str] | None = None,
        hook: str | None = None,
        two_pass: bool = False,
        summarize: bool = False,
        glossary: list[dict[str, str]] | None = None,
        channel_id: str | None = None,
        translation_style: str | None = None,
        length_fit: bool = False,
    ) -> dict:
        body: dict = {
            "language": language,
            "two_pass": two_pass,
            "summarize": summarize,
            "length_fit": length_fit,
        }
        if captions is not None:
            body["captions"] = captions
        if hook is not None:
            body["hook"] = hook
        if glossary is not None:
            body["glossary"] = glossary
        if channel_id is not None:
            body["channel_id"] = channel_id
        if translation_style is not None:
            body["translation_style"] = translation_style
        return self._check(self.http.post(f"/v1/jobs/{quote(job_id, safe='')}/translations", json=body, timeout=180))

    def get_glossary(self, channel_id: str | None = None, *, include_default: bool = True) -> dict:
        params: dict[str, str] = {"include_default": str(include_default).lower()}
        if channel_id is not None:
            params["channel_id"] = channel_id
        return self._check(self._get("/v1/glossaries", params=params))

    def set_glossary(self, terms: list[dict[str, str]], channel_id: str | None = None) -> dict:
        body: dict = {"terms": terms}
        if channel_id is not None:
            body["channel_id"] = channel_id
        return self._check(self.http.put("/v1/glossaries", json=body))

    def add_glossary_terms(self, terms: list[dict[str, str]], channel_id: str | None = None) -> dict:
        body: dict = {"terms": terms}
        if channel_id is not None:
            body["channel_id"] = channel_id
        return self._check(self.http.post("/v1/glossaries/terms", json=body))

    def delete_glossary_term(self, src: str, channel_id: str | None = None) -> dict:
        params = {"channel_id": channel_id} if channel_id is not None else None
        return self._check(self.http.delete(f"/v1/glossaries/terms/{quote(src, safe='')}", params=params))

    def validate_subtitles(self, body: dict) -> dict:
        return self._check(self.http.post("/v1/subtitles/validate", json=body))

    def validate_job_subtitles(self, job_id: str, body: dict | None = None) -> dict:
        return self._check(self.http.post(f"/v1/jobs/{quote(job_id, safe='')}/subtitles/validate", json=body or {}))

    def export_job_subtitles(
        self,
        job_id: str,
        *,
        fmt: str = "srt",
        reflow: bool = False,
        max_chars_per_line: int | None = None,
    ) -> dict:
        params: dict[str, object] = {"format": fmt, "reflow": str(reflow).lower()}
        if max_chars_per_line is not None:
            params["max_chars_per_line"] = max_chars_per_line
        return self._check(self._get(f"/v1/jobs/{quote(job_id, safe='')}/subtitles", params=params))

    def optimize_job_subtitles(self, job_id: str, body: dict | None = None) -> dict:
        return self._check(
            self.http.post(f"/v1/jobs/{quote(job_id, safe='')}/subtitles/optimize", json=body or {}, timeout=180)
        )

    def dub_job(self, job_id: str, body: dict) -> dict:
        return self._check(self.http.post(f"/v1/jobs/{quote(job_id, safe='')}/dub", json=body, timeout=180))

    # ---------- dead-letter queue (quarantined jobs) ----------

    def dlq_jobs(self, limit: int = 20, before: str | None = None) -> list:
        params: dict = {"limit": limit}
        if before:
            params["before"] = before
        return self._check(self._get("/v1/jobs/dead-letter", params=params))

    def dlq_job(self, job_id: str) -> dict:
        return self._check(self._get(f"/v1/jobs/dead-letter/{quote(str(job_id), safe='')}"))

    def requeue_job(self, job_id: str, reason: str | None = None) -> dict:
        body = {"reason": reason} if reason else {}
        return self._check(self.http.post(f"/v1/jobs/{quote(str(job_id), safe='')}/requeue", json=body))

    def set_timeout(self, timeout: float) -> None:
        """Update the HTTP client's default request timeout in seconds."""
        self._explicit_timeout = float(timeout)
        self.timeout = self._explicit_timeout
        if hasattr(self.http, "timeout"):
            self.http.timeout = httpx.Timeout(self.timeout)

    # ---------- declarative timeline renders (/v1/renders) ----------

    def render_spec_schema(self) -> dict:
        """Fetch the published JSON Schema for declarative render spec v1."""
        return self._check(self._get("/v1/schemas/render-spec/1"))

    def validate_render(self, spec: dict) -> dict:
        """Validate a declarative render spec; returns all errors with RFC 6901 JSON pointers."""
        return self._check(self.http.post("/v1/renders/validate", json=spec))

    def estimate_render(self, spec: dict) -> dict:
        """Estimate duration, quota impact, and provider cost for a declarative render spec."""
        return self._check(self.http.post("/v1/renders/estimate", json=spec))

    def submit_render(self, spec: dict, *, idempotency_key: str | None = None) -> dict:
        """Validate and enqueue a declarative render job (returns 202 job receipt)."""
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else {}
        return self._check(self.http.post("/v1/renders", json=spec, headers=headers))

    def render_job(self, render_id: str, *, wait_s: int | None = None) -> dict:
        """Fetch status, metadata, and signed download URLs for a declarative render job."""
        params = {"wait_s": wait_s} if wait_s is not None else None
        timeout = max(30, wait_s + 15) if wait_s else 30
        return self._check(self._get(f"/v1/renders/{quote(str(render_id), safe='')}", params=params, timeout=timeout))

    def render_frame(self, render_id: str, t: float = 0.0, dest: Path | None = None) -> bytes | Path:
        """Fetch a single-frame preview PNG at timestamp `t` (seconds); writes to `dest` when given."""
        r = self._get(
            f"/v1/renders/{quote(str(render_id), safe='')}/frame",
            params={"t": t},
            timeout=60,
        )
        if r.is_error:
            self._check(r)
        if dest is not None:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(r.content)
            return dest
        return r.content

    def wait_for_render(self, render_id: str, timeout_s: float = 600.0) -> dict:
        """Hold on GET /v1/renders/{id}?wait_s=... until terminal or `timeout_s` passes."""
        deadline = time.monotonic() + timeout_s
        while True:
            left = deadline - time.monotonic()
            wait_s = min(25, max(1, int(left + 0.999))) if left > 0 else 0
            job = self.render_job(render_id, wait_s=wait_s)
            if job["status"] in ("succeeded", "failed", "cancelled") or left <= 0:
                return job

    # ---------- provider budget reservations and reconciliation ----------

    def budget_summary(self, *, month: str | None = None, job_id: str | None = None) -> dict:
        """Aggregate monthly/job provider budget usage, caps, and unresolved reservations."""
        params: dict[str, str] = {}
        if month is not None:
            params["month"] = month
        if job_id is not None:
            params["job_id"] = job_id
        return self._check(self._get("/v1/budget/summary", params=params or None))

    def budget_reservations(
        self,
        *,
        job_id: str | None = None,
        state: str | None = None,
        provider: str | None = None,
        month: str | None = None,
        limit: int = 50,
    ) -> list:
        """List this tenant's persistent provider budget reservations."""
        params: dict[str, object] = {"limit": limit}
        if job_id is not None:
            params["job_id"] = job_id
        if state is not None:
            params["state"] = state
        if provider is not None:
            params["provider"] = provider
        if month is not None:
            params["month"] = month
        return self._check(self._get("/v1/budget/reservations", params=params))

    def budget_reservation(self, reservation_id: str) -> dict:
        """Fetch one provider budget reservation owned by this tenant."""
        return self._check(self._get(f"/v1/budget/reservations/{quote(reservation_id, safe='')}"))

    def budget_reconcile(
        self,
        reservation_id: str,
        *,
        actual_usd: float | None = None,
        release: bool = False,
        note: str,
    ) -> dict:
        """Reconcile an uncertain or stale provider reservation as settled or released."""
        body: dict[str, object] = {"release": release, "note": note}
        if actual_usd is not None:
            body["actual_usd"] = actual_usd
        return self._check(
            self.http.post(f"/v1/budget/reservations/{quote(reservation_id, safe='')}/reconcile", json=body)
        )

    def auth_signup(
        self,
        email: str,
        password: str,
        *,
        name: str | None = None,
        mint_api_key: bool = True,
    ) -> dict:
        body: dict = {"email": email, "password": password, "mint_api_key": mint_api_key}
        if name:
            body["name"] = name
        return self._check(self.http.post("/v1/auth/signup", json=body))

    def auth_login(self, email: str, password: str, *, mint_api_key: bool = True) -> dict:
        body = {"email": email, "password": password, "mint_api_key": mint_api_key}
        return self._check(self.http.post("/v1/auth/login", json=body))

    def auth_logout(self) -> dict:
        return self._check(self.http.post("/v1/auth/logout"))

    def auth_me(self) -> dict:
        return self._check(self._get("/v1/auth/me"))

    def auth_verify_email(self, token: str) -> dict:
        return self._check(self.http.post("/v1/auth/verify-email", json={"token": token}))

    def auth_password_reset_request(self, email: str) -> dict:
        return self._check(self.http.post("/v1/auth/password-reset/request", json={"email": email}))

    def auth_password_reset_confirm(self, token: str, new_password: str) -> dict:
        return self._check(
            self.http.post("/v1/auth/password-reset/confirm", json={"token": token, "new_password": new_password})
        )

    def billing_status(self) -> dict:
        return self._check(self._get("/v1/billing/status"))

    def billing_plans(self) -> list[dict]:
        return self._check(self._get("/v1/billing/plans"))

    def benchmark_render(
        self,
        *,
        width: int = 1080,
        height: int = 1920,
        fps: int = 30,
        duration_s: float = 10.0,
        chunk_frames: int = 90,
        concurrency: int = 4,
        verify_hashes: bool = True,
    ) -> dict:
        body = {
            "width": width,
            "height": height,
            "fps": fps,
            "duration_s": duration_s,
            "chunk_frames": chunk_frames,
            "concurrency": concurrency,
            "verify_hashes": verify_hashes,
        }
        return self._check(self.http.post("/v1/creative/renders/benchmark", json=body, timeout=300))

    def account_spend(self, *, month: str | None = None) -> dict:
        params = {"month": month} if month is not None else None
        return self._check(self._get("/v1/account/spend", params=params))

    # ---------- ingest transforms, durable serve registry, and tenant destinations ----------

    def ingest_transform(
        self,
        *,
        transforms: list[dict],
        upload_id: str | None = None,
        url: str | None = None,
        filename: str | None = None,
        retention_ttl_s: int | None = None,
    ) -> dict:
        """Transcode uploaded or public-HTTPS media into durable Serve renditions (POST /v1/ingest/transforms)."""
        body: dict[str, object] = {"transforms": transforms}
        if upload_id is not None:
            body["upload_id"] = upload_id
        if url is not None:
            body["url"] = url
        if filename is not None:
            body["filename"] = filename
        if retention_ttl_s is not None:
            body["retention_ttl_s"] = retention_ttl_s
        return self._check(self.http.post("/v1/ingest/transforms", json=body, timeout=180))

    def serve_assets(
        self,
        *,
        kind: str | None = None,
        job_id: str | None = None,
        include_expired: bool = False,
        limit: int = 50,
    ) -> list[dict]:
        """List durable Serve assets belonging to this tenant (GET /v1/serve/assets)."""
        params: dict[str, object] = {"limit": limit}
        if kind is not None:
            params["kind"] = kind
        if job_id is not None:
            params["job_id"] = job_id
        if include_expired:
            params["include_expired"] = "true"
        return self._check(self._get("/v1/serve/assets", params=params))

    def serve_asset(self, asset_id: str) -> dict:
        """Inspect one durable Serve asset owned by this tenant (GET /v1/serve/assets/{id})."""
        return self._check(self._get(f"/v1/serve/assets/{quote(str(asset_id), safe='')}"))

    def delete_serve_asset(self, asset_id: str) -> None:
        """Delete one durable Serve asset owned by this tenant (DELETE /v1/serve/assets/{id})."""
        r = self.http.delete(f"/v1/serve/assets/{quote(str(asset_id), safe='')}")
        if r.is_error:
            self._check(r)

    def serve_render(self, render_id: str) -> dict:
        """Inspect durable Serve assets and delivery receipts for a render job (GET /v1/serve/renders/{id})."""
        return self._check(self._get(f"/v1/serve/renders/{quote(str(render_id), safe='')}"))

    def destinations(self, *, kind: str | None = None, limit: int = 50) -> list[dict]:
        """List this tenant's configured delivery destinations (GET /v1/destinations)."""
        params: dict[str, object] = {"limit": limit}
        if kind is not None:
            params["kind"] = kind
        return self._check(self._get("/v1/destinations", params=params))

    def create_destination(
        self,
        name: str,
        kind: str,
        *,
        config: dict | None = None,
        credentials: dict | None = None,
        enabled: bool = True,
    ) -> dict:
        """Create an encrypted tenant delivery destination (POST /v1/destinations)."""
        body: dict[str, object] = {
            "name": name,
            "kind": kind,
            "config": config or {},
            "credentials": credentials or {},
            "enabled": enabled,
        }
        return self._check(self.http.post("/v1/destinations", json=body))

    def destination(self, destination_id: str) -> dict:
        """Show one tenant delivery destination (GET /v1/destinations/{id})."""
        return self._check(self._get(f"/v1/destinations/{quote(str(destination_id), safe='')}"))

    def update_destination(
        self,
        destination_id: str,
        *,
        name: str | None = None,
        config: dict | None = None,
        credentials: dict | None = None,
        enabled: bool | None = None,
    ) -> dict:
        """Update a tenant delivery destination (PATCH /v1/destinations/{id})."""
        body: dict[str, object] = {}
        if name is not None:
            body["name"] = name
        if config is not None:
            body["config"] = config
        if credentials is not None:
            body["credentials"] = credentials
        if enabled is not None:
            body["enabled"] = enabled
        return self._check(self.http.patch(f"/v1/destinations/{quote(str(destination_id), safe='')}", json=body))

    def delete_destination(self, destination_id: str) -> None:
        """Delete a tenant delivery destination (DELETE /v1/destinations/{id})."""
        r = self.http.delete(f"/v1/destinations/{quote(str(destination_id), safe='')}")
        if r.is_error:
            self._check(r)

    def destination_deliveries(
        self,
        destination_id: str,
        *,
        job_id: str | None = None,
        limit: int = 50,
    ) -> list[dict]:
        """List delivery receipts for one tenant destination (GET /v1/destinations/{id}/deliveries)."""
        params: dict[str, object] = {"limit": limit}
        if job_id is not None:
            params["job_id"] = job_id
        return self._check(
            self._get(f"/v1/destinations/{quote(str(destination_id), safe='')}/deliveries", params=params)
        )

    def destination_delivery(self, delivery_id: str) -> dict:
        """Inspect one destination delivery receipt (GET /v1/destinations/deliveries/{id})."""
        return self._check(self._get(f"/v1/destinations/deliveries/{quote(str(delivery_id), safe='')}"))

    def retry_destination_delivery(self, delivery_id: str) -> dict:
        """Trigger an immediate retry for a destination delivery (POST /v1/destinations/deliveries/{id}/retry)."""
        return self._check(self.http.post(f"/v1/destinations/deliveries/{quote(str(delivery_id), safe='')}/retry"))

    # ---------- parameterized render templates ({{merge}}) ----------

    def list_render_templates(self, *, limit: int = 50, offset: int = 0) -> list[dict]:
        """List this tenant's parameterized RenderSpec templates."""
        return self._check(self._get("/v1/render-templates", params={"limit": limit, "offset": offset}))

    def create_render_template(
        self,
        *,
        name: str,
        spec_template: dict,
        description: str | None = None,
        variables: list[dict] | None = None,
    ) -> dict:
        """Create a tenant-scoped parameterized RenderSpec template."""
        body: dict = {"name": name, "spec_template": spec_template}
        if description is not None:
            body["description"] = description
        if variables is not None:
            body["variables"] = variables
        return self._check(self.http.post("/v1/render-templates", json=body))

    def get_render_template(self, template_id: str) -> dict:
        """Fetch one render template owned by this tenant."""
        return self._check(self._get(f"/v1/render-templates/{quote(str(template_id), safe='')}"))

    def update_render_template(
        self,
        template_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        spec_template: dict | None = None,
        variables: list[dict] | None = None,
    ) -> dict:
        """Update a render template and bump its version."""
        body: dict = {}
        if name is not None:
            body["name"] = name
        if description is not None:
            body["description"] = description
        if spec_template is not None:
            body["spec_template"] = spec_template
        if variables is not None:
            body["variables"] = variables
        return self._check(self.http.patch(f"/v1/render-templates/{quote(str(template_id), safe='')}", json=body))

    def delete_render_template(self, template_id: str) -> None:
        """Delete one render template owned by this tenant."""
        r = self.http.delete(f"/v1/render-templates/{quote(str(template_id), safe='')}")
        if r.is_error:
            self._check(r)

    def preview_render_template(self, template_id: str, variables: dict | None = None) -> dict:
        """Dry-run ``{{merge}}`` substitution and RenderSpec validation without queuing a job."""
        return self._check(
            self.http.post(
                f"/v1/render-templates/{quote(str(template_id), safe='')}/preview",
                json={"variables": variables or {}},
            )
        )

    def render_from_template(
        self,
        template_id: str,
        variables: dict | None = None,
        *,
        idempotency_key: str | None = None,
    ) -> dict:
        """Merge typed variables into a render template and enqueue one deterministic render job."""
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        return self._check(
            self.http.post(
                f"/v1/render-templates/{quote(str(template_id), safe='')}/render",
                json={"variables": variables or {}},
                headers=headers,
            )
        )

    def batch_render_from_template(
        self,
        template_id: str,
        *,
        rows: list[dict] | None = None,
        csv_data: str | None = None,
        name: str | None = None,
        strict: bool = False,
        idempotency_key: str | None = None,
    ) -> dict:
        """Stamp JSON rows or CSV text through a render template and enqueue a batch of render jobs."""
        body: dict = {"strict": strict}
        if name is not None:
            body["name"] = name
        if rows is not None:
            body["rows"] = rows
        if csv_data is not None:
            body["csv"] = csv_data
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        return self._check(
            self.http.post(
                f"/v1/render-templates/{quote(str(template_id), safe='')}/batch",
                json=body,
                headers=headers,
            )
        )

    # ---------- illustrated explainer (VS-15-002) ----------

    def illustrated_styles(self) -> dict:
        """List available illustrated-explainer style profiles, shot kinds, and camera moves."""
        return self._check(self._get("/v1/illustrated/styles"))

    def illustrated_style(self, style_id: str) -> dict:
        """Inspect one built-in illustrated-explainer style profile."""
        return self._check(self._get(f"/v1/illustrated/styles/{quote(style_id, safe='')}"))

    def illustrated_plan(self, body: dict) -> dict:
        """Plan 16:9 illustrated-explainer beats from chapters and a ReferenceProfile."""
        return self._check(self.http.post("/v1/illustrated/plan", json=body))

    def illustrated_validate(self, body: dict) -> dict:
        """Validate an illustrated-explainer plan (sentence coverage, cues, shot bounds, character lock)."""
        return self._check(self.http.post("/v1/illustrated/validate", json=body))

    def illustrated_character_check(self, body: dict) -> dict:
        """Run structural SVG character lock and calibrated cross-beat vision consistency check."""
        return self._check(self.http.post("/v1/illustrated/character-check", json=body, timeout=180))

    def illustrated_contact_sheet(self, body: dict) -> dict:
        """Render a labeled mid-frame contact sheet preview before the full render."""
        return self._check(self.http.post("/v1/illustrated/contact-sheet", json=body, timeout=180))

    def illustrated_render(self, body: dict, *, idempotency_key: str | None = None) -> dict:
        """Render an illustrated-explainer episode with per-shot caching, vision QA, and ffprobe."""
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        return self._check(self.http.post("/v1/illustrated/render", json=body, headers=headers, timeout=600))

    def illustrated_episodes(self) -> list[dict]:
        """List this tenant's illustrated-explainer episodes."""
        return self._check(self._get("/v1/illustrated/episodes"))

    def illustrated_episode(self, episode_id: str) -> dict:
        """Fetch one tenant-owned illustrated-explainer episode."""
        return self._check(self._get(f"/v1/illustrated/episodes/{quote(episode_id, safe='')}"))

    # ---------- quality scorecard (VS-15-007) ----------

    def scorecard(self, job_id: str) -> dict:
        return self._check(self._get(f"/v1/jobs/{quote(str(job_id), safe='')}/scorecard"))

    def run_scorecard(self, job_id: str, reference_profile_id: str | None = None) -> dict:
        body = {"reference_profile_id": reference_profile_id} if reference_profile_id else {}
        return self._check(self.http.post(f"/v1/jobs/{quote(str(job_id), safe='')}/scorecard", json=body, timeout=600))

    def scorecard_verdict(self, job_id: str, verdict: str, note: str = "") -> dict:
        body = {"verdict": verdict, "note": note}
        return self._check(self.http.post(f"/v1/jobs/{quote(str(job_id), safe='')}/scorecard/verdict", json=body))

    # ---------- social publishing (VS-07-010) ----------

    def social_accounts(self, channel_id: str) -> list:
        return self._check(self._get(f"/v1/channels/{channel_id}/platforms"))

    def put_social_account(self, channel_id: str, platform: str, body: dict) -> dict:
        return self._check(self.http.put(f"/v1/channels/{channel_id}/platforms/{platform}", json=body))

    def delete_social_account(self, channel_id: str, platform: str) -> dict:
        return self._check(self.http.delete(f"/v1/channels/{channel_id}/platforms/{platform}"))

    def social_posts(
        self, channel_id: str | None = None, platform: str | None = None, state: str | None = None, limit: int = 100
    ) -> list:
        params: dict = {"limit": limit}
        if channel_id:
            params["channel_id"] = channel_id
        if platform:
            params["platform"] = platform
        if state:
            params["state"] = state
        return self._check(self._get("/v1/publications", params=params))

    # ---------- Audio polish (VS-08-010) ----------

    def audio_polish_capabilities(self) -> dict:
        """Report available audio polish backends (loudnorm, RNNoise, DeepFilterNet, showwaves)."""
        return self._check(self.http.get("/v1/audio-polish/capabilities"))

    def audio_polish_measure(
        self,
        *,
        upload_id: str | None = None,
        job_id: str | None = None,
        target_lufs: float = -14.0,
        true_peak_db: float = -1.5,
        tolerance_lu: float = 1.0,
    ) -> dict:
        """Measure EBU R128 loudness on an owned upload or finished job."""
        body: dict = {
            "target_lufs": target_lufs,
            "true_peak_db": true_peak_db,
            "tolerance_lu": tolerance_lu,
        }
        if upload_id is not None:
            body["upload_id"] = upload_id
        if job_id is not None:
            body["job_id"] = job_id
        return self._check(self.http.post("/v1/audio-polish/measure", json=body))

    def audio_polish_normalize(
        self,
        *,
        upload_id: str | None = None,
        job_id: str | None = None,
        target_lufs: float = -14.0,
        true_peak_db: float = -1.5,
        tolerance_lu: float = 1.0,
        output_format: str = "auto",
        idempotency_key: str | None = None,
    ) -> dict:
        """Queue two-pass EBU R128 loudness normalization (-14 LUFS +/- 1.0) on an owned upload or job."""
        body: dict = {
            "target_lufs": target_lufs,
            "true_peak_db": true_peak_db,
            "tolerance_lu": tolerance_lu,
            "output_format": output_format,
        }
        if upload_id is not None:
            body["upload_id"] = upload_id
        if job_id is not None:
            body["job_id"] = job_id
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        return self._check(self.http.post("/v1/audio-polish/normalize", json=body, headers=headers))

    def audio_polish_denoise(
        self,
        *,
        upload_id: str | None = None,
        job_id: str | None = None,
        backend: str = "auto",
        noise_floor_db: float = -25.0,
        mix: float = 1.0,
        highpass_hz: int = 80,
        normalize: bool = True,
        target_lufs: float = -14.0,
        true_peak_db: float = -1.5,
        tolerance_lu: float = 1.0,
        output_format: str = "auto",
        idempotency_key: str | None = None,
    ) -> dict:
        """Queue process-isolated speech noise removal on an owned upload or job."""
        body: dict = {
            "backend": backend,
            "noise_floor_db": noise_floor_db,
            "mix": mix,
            "highpass_hz": highpass_hz,
            "normalize": normalize,
            "target_lufs": target_lufs,
            "true_peak_db": true_peak_db,
            "tolerance_lu": tolerance_lu,
            "output_format": output_format,
        }
        if upload_id is not None:
            body["upload_id"] = upload_id
        if job_id is not None:
            body["job_id"] = job_id
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        return self._check(self.http.post("/v1/audio-polish/denoise", json=body, headers=headers))

    def audio_polish_waveform(
        self,
        upload_id: str,
        *,
        background_upload_id: str | None = None,
        background_hex: str = "#0B1020",
        video_width: int = 1080,
        video_height: int = 1920,
        waveform_enabled: bool = True,
        waveform: dict | None = None,
        fps: int = 30,
        normalize: bool = True,
        denoise: bool = False,
        denoise_backend: str = "auto",
        denoise_noise_floor_db: float = -25.0,
        denoise_mix: float = 1.0,
        denoise_highpass_hz: int = 80,
        idempotency_key: str | None = None,
    ) -> dict:
        """Queue an audio-led MP4 render with optional waveform overlay, denoise, and -14 LUFS loudness norm."""
        body: dict = {
            "upload_id": upload_id,
            "background_hex": background_hex,
            "video_width": video_width,
            "video_height": video_height,
            "waveform_enabled": waveform_enabled,
            "fps": fps,
            "normalize": normalize,
            "denoise": denoise,
            "denoise_backend": denoise_backend,
            "denoise_noise_floor_db": denoise_noise_floor_db,
            "denoise_mix": denoise_mix,
            "denoise_highpass_hz": denoise_highpass_hz,
        }
        if background_upload_id is not None:
            body["background_upload_id"] = background_upload_id
        if waveform is not None:
            body["waveform"] = waveform
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        return self._check(self.http.post("/v1/audio-polish/waveform", json=body, headers=headers))

    def audio_polish_verify(self, job_id: str) -> dict:
        """Read verify.json (including loudnorm telemetry) for a tenant-owned finished job."""
        return self._check(self.http.get(f"/v1/audio-polish/jobs/{quote(str(job_id), safe='')}/verify"))

    def audio_polish_download_file(self, job_id: str, filename: str, dest: Path) -> Path:
        """Download one artifact from a tenant-owned finished audio-polish job."""
        url = f"/v1/audio-polish/jobs/{quote(str(job_id), safe='')}/files/{quote(str(filename), safe='')}"
        dest_path = Path(dest)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        with self.http.stream("GET", url) as r:
            if r.is_error:
                r.read()
                self._check(r)
            part = dest_path.with_suffix(dest_path.suffix + ".part")
            with part.open("wb") as handle:
                for chunk in r.iter_bytes():
                    handle.write(chunk)
            part.replace(dest_path)
        return dest_path

    # ---------- tenant media library (/v1/media) ----------

    def media_items(
        self,
        *,
        category: str | None = None,
        tag: str | None = None,
        q: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict]:
        """List ready assets in the authenticated tenant's media library (GET /v1/media)."""
        params: dict[str, object] = {"limit": limit, "offset": offset}
        if category is not None:
            params["category"] = category
        if tag is not None:
            params["tag"] = tag
        if q is not None:
            params["q"] = q
        return self._check(self._get("/v1/media", params=params))

    def upload_media_item(
        self,
        path: Path,
        *,
        category: str,
        rights_attested: bool = True,
        license_basis: str = "customer-owned",
        attested_by: str | None = None,
        attested_at: str | None = None,
        attribution: str | None = None,
        tags: list[str] | str | None = None,
        filename: str | None = None,
    ) -> dict:
        """Upload a reusable image, clip, RGBA logo, or music file via POST /v1/media."""
        src = Path(path)
        data: dict[str, str] = {
            "category": category,
            "rights_attested": "true" if rights_attested else "false",
            "license_basis": license_basis,
        }
        if attested_by is not None:
            data["attested_by"] = attested_by
        if attested_at is not None:
            data["attested_at"] = attested_at
        if attribution is not None:
            data["attribution"] = attribution
        if tags is not None:
            data["tags"] = ",".join(tags) if isinstance(tags, list) else str(tags)
        if filename is not None:
            data["filename"] = filename
        with src.open("rb") as fh:
            return self._check(
                self.http.post(
                    "/v1/media",
                    data=data,
                    files={"file": (filename or src.name, fh, "application/octet-stream")},
                    timeout=300,
                )
            )

    def media_item(self, media_id: str) -> dict:
        """Inspect one tenant media library asset (GET /v1/media/items/{media_id})."""
        return self._check(self._get(f"/v1/media/items/{quote(str(media_id), safe='')}"))

    def download_media_item(self, media_id: str, dest: Path) -> Path:
        """Download verified bytes of a tenant media library asset (GET /v1/media/items/{media_id}/content)."""
        target = Path(dest)
        target.parent.mkdir(parents=True, exist_ok=True)
        with self.http.stream("GET", f"/v1/media/items/{quote(str(media_id), safe='')}/content", timeout=300) as r:
            if r.is_error:
                r.read()
                self._check(r)
            with target.open("wb") as fh:
                for chunk in r.iter_bytes():
                    fh.write(chunk)
        return target

    def delete_media_item(self, media_id: str) -> dict:
        """Delete a tenant media library asset (DELETE /v1/media/items/{media_id})."""
        return self._check(self.http.delete(f"/v1/media/items/{quote(str(media_id), safe='')}"))

    def create_job_with_media(
        self,
        topic: str,
        *,
        template: str = "bold",
        script: str | None = None,
        scene_media_ids: list[str] | None = None,
        music_media_id: str | None = None,
        logo_media_id: str | None = None,
        logo_corner: str | None = None,
        music_gain_db: float | None = None,
        music_duck: bool | None = None,
        idempotency_key: str | None = None,
    ) -> dict:
        """Queue a video job referencing tenant media library scene assets, RGBA logo, and/or music bed."""
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        body: dict[str, object] = {"topic": topic, "template": template}
        if script is not None:
            body["script"] = script
        if scene_media_ids:
            body["scene_media_ids"] = list(scene_media_ids)
        if music_media_id is not None:
            body["music_media_id"] = music_media_id
        if logo_media_id is not None:
            body["logo_media_id"] = logo_media_id
        if logo_corner is not None:
            body["logo_corner"] = logo_corner
        if music_gain_db is not None:
            body["music_gain_db"] = music_gain_db
        if music_duck is not None:
            body["music_duck"] = music_duck
        return self._check(self.http.post("/v1/jobs", json=body, headers=headers))

    # ---------- Multi-format exports (VS-08-009 / VS-08-013) ----------

    def export_video(
        self,
        job_id: str,
        preset: str = "vertical",
        *,
        fps: int = 30,
        resolution: str = "1080p",
        include_gif: bool = False,
        include_greenscreen_captions: bool = False,
        chroma_hex: str = "#00FF00",
        gif_width: int = 540,
        gif_fps: int = 15,
        gif_max_duration_ms: int = 15_000,
    ) -> dict:
        """Queue a multi-format export (preset, 1080p/1440p/2160p, 30/60 fps, optional GIF & green-screen)."""
        body: dict[str, object] = {
            "preset": preset,
            "fps": fps,
            "include_gif": include_gif,
            "include_greenscreen_captions": include_greenscreen_captions,
        }
        if resolution != "1080p":
            body["resolution"] = resolution
        if include_greenscreen_captions or chroma_hex != "#00FF00":
            body["chroma_hex"] = chroma_hex
        if include_gif or gif_width != 540:
            body["gif_width"] = gif_width
        if include_gif or gif_fps != 15:
            body["gif_fps"] = gif_fps
        if include_gif or gif_max_duration_ms != 15_000:
            body["gif_max_duration_ms"] = gif_max_duration_ms
        return self._check(self.http.post(f"/v1/jobs/{quote(str(job_id), safe='')}/exports", json=body))

    def export_files(self, job_id: str) -> dict:
        """Return signed download URLs and TTL for a succeeded job (including captions.vtt, GIF, green-screen)."""
        return self._check(self._get(f"/v1/jobs/{quote(str(job_id), safe='')}/files"))

    def create_magic_clips(
        self,
        upload_id: str,
        *,
        count: int = 5,
        min_seconds: int = 15,
        max_seconds: int = 60,
        srt: str | None = None,
        segments: list[dict] | None = None,
        caption_style: str | None = None,
        language: str | None = None,
        name: str | None = None,
    ) -> dict:
        """Create N vertical captioned Short child jobs from an uploaded long video (POST /v1/clips)."""
        body: dict = {
            "upload_id": str(upload_id),
            "count": count,
            "min_seconds": min_seconds,
            "max_seconds": max_seconds,
        }
        if srt is not None:
            body["srt"] = srt
        if segments is not None:
            body["segments"] = segments
        if caption_style is not None:
            body["caption_style"] = caption_style
        if language is not None:
            body["language"] = language
        if name is not None:
            body["name"] = name
        return self._check(self.http.post("/v1/clips", json=body))

    def list_magic_clips(
        self,
        *,
        upload_id: str | None = None,
        batch_id: str | None = None,
        limit: int = 50,
    ) -> dict:
        """List Magic Clips child jobs sorted by score descending (GET /v1/clips)."""
        params: dict[str, object] = {"limit": limit}
        if upload_id is not None:
            params["upload_id"] = str(upload_id)
        if batch_id is not None:
            params["batch_id"] = str(batch_id)
        return self._check(self.http.get("/v1/clips", params=params))

    def get_magic_clips_batch(self, batch_id: str) -> dict:
        """Fetch one Magic Clips batch and its child jobs sorted by score descending (GET /v1/clips/{batch_id})."""
        return self._check(self.http.get(f"/v1/clips/{quote(str(batch_id), safe='')}"))

    # ---------- Auto-reframe (VS-07-004) ----------

    def reframe_status(self) -> dict:
        """Check availability of MediaPipe, the built-in speaker detector, and FFmpeg (GET /v1/reframe/status)."""
        return self._check(self.http.get("/v1/reframe/status"))

    def create_reframe(
        self,
        *,
        source_upload_id: str | None = None,
        source_job_id: str | None = None,
        detector: str = "auto",
        output_width: int = 1080,
        output_height: int = 1920,
        fps: int = 30,
        sample_fps: float = 12.0,
        min_face_ratio: float | None = None,
        min_hold_s: float | None = None,
        max_pan_px_per_sec: float | None = None,
        deadband_px: float | None = None,
        smoothing_alpha: float | None = None,
        idempotency_key: str | None = None,
    ) -> dict:
        """Queue an asynchronous face-tracking 9:16 auto-reframe job (POST /v1/reframe)."""
        body: dict = {
            "detector": detector,
            "output_width": output_width,
            "output_height": output_height,
            "fps": fps,
            "sample_fps": sample_fps,
        }
        if source_upload_id is not None:
            body["source_upload_id"] = str(source_upload_id)
        if source_job_id is not None:
            body["source_job_id"] = str(source_job_id)
        if min_face_ratio is not None:
            body["min_face_ratio"] = min_face_ratio
        if min_hold_s is not None:
            body["min_hold_s"] = min_hold_s
        if max_pan_px_per_sec is not None:
            body["max_pan_px_per_sec"] = max_pan_px_per_sec
        if deadband_px is not None:
            body["deadband_px"] = deadband_px
        if smoothing_alpha is not None:
            body["smoothing_alpha"] = smoothing_alpha
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        return self._check(self.http.post("/v1/reframe", json=body, headers=headers))

    def list_reframes(self, *, limit: int = 20, before: str | None = None) -> list[dict]:
        """List this tenant's auto-reframe jobs, newest first (GET /v1/reframe)."""
        params: dict[str, object] = {"limit": limit}
        if before is not None:
            params["before"] = before
        return self._check(self.http.get("/v1/reframe", params=params))

    def get_reframe(self, job_id: str, *, wait_s: int | None = None) -> dict:
        """Fetch one auto-reframe job, telemetry, verify.json, and signed download links (GET /v1/reframe/{id})."""
        params: dict[str, object] = {}
        if wait_s is not None:
            params["wait_s"] = wait_s
        return self._check(self.http.get(f"/v1/reframe/{quote(str(job_id), safe='')}", params=params or None))

    def get_reframe_verify(self, job_id: str) -> dict:
        """Fetch the recorded verify.json telemetry for a succeeded auto-reframe job (GET /v1/reframe/{id}/verify)."""
        return self._check(self.http.get(f"/v1/reframe/{quote(str(job_id), safe='')}/verify"))

    def download_reframe_file(self, job_id: str, filename: str, dest: Path) -> Path:
        """Download output.mp4 or verify.json from a succeeded auto-reframe job (GET /v1/reframe/{id}/files/{name})."""
        target = Path(dest)
        target.parent.mkdir(parents=True, exist_ok=True)
        path = f"/v1/reframe/{quote(str(job_id), safe='')}/files/{quote(str(filename), safe='')}"
        with self.http.stream("GET", path) as resp:
            if resp.is_error:
                resp.read()
                self._check(resp)
            with target.open("wb") as fh:
                for chunk in resp.iter_bytes():
                    fh.write(chunk)
        return target

    # ------------------------------------------------------------------ multimodal sources (VS-08-011)

    def create_source_job(
        self,
        source: dict,
        *,
        topic: str | None = None,
        template: str = "bold",
        idempotency_key: str | None = None,
        caption_style: str | None = None,
        caption_font: str | None = None,
        caption_emoji: bool | None = None,
        webhook_url: str | None = None,
        webhook_events: list[str] | None = None,
        preset_id: str | None = None,
        brand_kit_id: str | None = None,
        channel_id: str | None = None,
    ) -> dict:
        """Queue one 9:16 video from a multimodal source (`url`, `pdf`, `social_post`, or `audio`) via POST /v1/jobs."""
        body: dict = {"source": source, "template": template}
        if topic is not None:
            body["topic"] = topic
        if caption_style is not None:
            body["caption_style"] = caption_style
        if caption_font is not None:
            body["caption_font"] = caption_font
        if caption_emoji is not None:
            body["caption_emoji"] = caption_emoji
        if webhook_url is not None:
            body["webhook_url"] = webhook_url
        if webhook_events is not None:
            body["webhook_events"] = webhook_events
        if preset_id is not None:
            body["preset_id"] = preset_id
        if brand_kit_id is not None:
            body["brand_kit_id"] = brand_kit_id
        if channel_id is not None:
            body["channel_id"] = channel_id
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        return self._check(self.http.post("/v1/jobs", json=body, headers=headers))

    def estimate_source_job(
        self,
        source: dict,
        *,
        topic: str | None = None,
        template: str = "bold",
    ) -> dict:
        """Validate a multimodal source job and estimate quota, duration, and cost via POST /v1/jobs/estimate."""
        body: dict = {"source": source, "template": template}
        if topic is not None:
            body["topic"] = topic
        return self._check(self.http.post("/v1/jobs/estimate", json=body))

    def filler_words(self, *, language: str | None = None) -> dict:
        """List built-in configurable filler words and phrases per language (GET /v1/transcript-cuts/fillers)."""
        params = {"language": language} if language else None
        return self._check(self.http.get("/v1/transcript-cuts/fillers", params=params))

    def job_transcript(self, job_id: str) -> dict:
        """Fetch the indexed transcript view, cut list, and captions for a finished upload job."""
        return self._check(self.http.get(f"/v1/jobs/{quote(str(job_id), safe='')}/transcript"))

    def preview_transcript_cuts(self, job_id: str, payload: dict) -> dict:
        """Dry-run filler/retake/word-deletion cuts on a job transcript without queueing a job."""
        return self._check(
            self.http.post(f"/v1/jobs/{quote(str(job_id), safe='')}/transcript/cuts/preview", json=payload)
        )

    def create_transcript_cut(self, job_id: str, payload: dict) -> dict:
        """Delete transcript words or fillers/retakes to queue a cut child job (POST /v1/jobs/{id}/transcript/cuts)."""
        return self._check(self.http.post(f"/v1/jobs/{quote(str(job_id), safe='')}/transcript/cuts", json=payload))

    # ---------- brand kits (VS-08-007) ----------

    def brand_kits(self) -> list[dict]:
        """List this tenant's active brand kits, default kit first."""
        return self._check(self._get("/v1/brand-kits"))

    def brand_kit(self, kit_id: str) -> dict:
        """Fetch one tenant-owned brand kit by id."""
        return self._check(self._get(f"/v1/brand-kits/{quote(str(kit_id), safe='')}"))

    def default_brand_kit(self) -> dict:
        """Fetch this tenant's default brand kit."""
        return self._check(self._get("/v1/brand-kits/default"))

    def create_brand_kit(
        self,
        name: str,
        *,
        slug: str | None = None,
        is_default: bool = False,
        colors: dict | None = None,
    ) -> dict:
        """Create a tenant brand kit."""
        body: dict = {"name": name, "is_default": is_default}
        if slug is not None:
            body["slug"] = slug
        if colors is not None:
            body["colors"] = colors
        return self._check(self.http.post("/v1/brand-kits", json=body))

    def update_brand_kit(
        self,
        kit_id: str,
        *,
        name: str | None = None,
        slug: str | None = None,
        is_default: bool | None = None,
        colors: dict | None = None,
        logo_position: str | None = None,
        logo_opacity: float | None = None,
        logo_scale_width_ratio: float | None = None,
        logo_margin_px: int | None = None,
        clear_logo: bool = False,
        clear_font: bool = False,
        clear_intro: bool = False,
        clear_outro: bool = False,
    ) -> dict:
        """Update brand kit metadata, caption colors, logo placement, or clear stored assets."""
        body: dict = {}
        if name is not None:
            body["name"] = name
        if slug is not None:
            body["slug"] = slug
        if is_default is not None:
            body["is_default"] = is_default
        if colors is not None:
            body["colors"] = colors
        if logo_position is not None:
            body["logo_position"] = logo_position
        if logo_opacity is not None:
            body["logo_opacity"] = logo_opacity
        if logo_scale_width_ratio is not None:
            body["logo_scale_width_ratio"] = logo_scale_width_ratio
        if logo_margin_px is not None:
            body["logo_margin_px"] = logo_margin_px
        if clear_logo:
            body["clear_logo"] = True
        if clear_font:
            body["clear_font"] = True
        if clear_intro:
            body["clear_intro"] = True
        if clear_outro:
            body["clear_outro"] = True
        return self._check(self.http.patch(f"/v1/brand-kits/{quote(str(kit_id), safe='')}", json=body))

    def delete_brand_kit(self, kit_id: str) -> dict:
        """Soft-delete a tenant-owned brand kit and unlink its stored media files."""
        return self._check(self.http.delete(f"/v1/brand-kits/{quote(str(kit_id), safe='')}"))

    def upload_brand_kit_logo(
        self,
        kit_id: str,
        path: Path,
        *,
        position: str = "top-right",
        opacity: float = 0.85,
        scale_width_ratio: float = 0.18,
        margin_px: int = 48,
    ) -> dict:
        """Upload or replace a brand kit's RGBA logo watermark."""
        file_path = Path(path)
        params = {
            "filename": file_path.name,
            "position": position,
            "opacity": opacity,
            "scale_width_ratio": scale_width_ratio,
            "margin_px": margin_px,
        }
        return self._check(
            self.http.put(
                f"/v1/brand-kits/{quote(str(kit_id), safe='')}/logo",
                params=params,
                content=file_path.read_bytes(),
                timeout=120,
            )
        )

    def upload_brand_kit_font(self, kit_id: str, path: Path) -> dict:
        """Upload or replace a brand kit's custom TTF/OTF caption font."""
        file_path = Path(path)
        return self._check(
            self.http.put(
                f"/v1/brand-kits/{quote(str(kit_id), safe='')}/font",
                params={"filename": file_path.name},
                content=file_path.read_bytes(),
                timeout=120,
            )
        )

    def upload_brand_kit_intro(self, kit_id: str, path: Path) -> dict:
        """Upload or replace a brand kit's intro bumper clip."""
        file_path = Path(path)
        return self._check(
            self.http.put(
                f"/v1/brand-kits/{quote(str(kit_id), safe='')}/intro",
                params={"filename": file_path.name},
                content=file_path.read_bytes(),
                timeout=600,
            )
        )

    def upload_brand_kit_outro(self, kit_id: str, path: Path) -> dict:
        """Upload or replace a brand kit's outro bumper clip."""
        file_path = Path(path)
        return self._check(
            self.http.put(
                f"/v1/brand-kits/{quote(str(kit_id), safe='')}/outro",
                params={"filename": file_path.name},
                content=file_path.read_bytes(),
                timeout=600,
            )
        )

    # ---------- custom templates, save-preset-from-job, and preset-backed batches (VS-08-008) ----------

    def save_preset_from_job(self, job_id: str, name: str, *, overrides: dict | None = None) -> dict:
        """Save a tenant-owned video job's settings as a named preset (POST /v1/jobs/{id}/preset)."""
        body: dict = {"name": name}
        if overrides:
            body["overrides"] = overrides
        return self._check(self.http.post(f"/v1/jobs/{quote(str(job_id), safe='')}/preset", json=body))

    def create_batch_with_preset(
        self,
        name: str,
        topics: list[str],
        *,
        preset_id: str | None = None,
        brand_kit_id: str | None = None,
        template: str | None = None,
        voice: str | None = None,
        speed: float | None = None,
        visuals: str | None = None,
        transition: str | None = None,
        effects: bool | None = None,
        music: str | None = None,
        caption_style: str | None = None,
        caption_font: str | None = None,
        caption_emoji: bool | None = None,
        visual_style: str | None = None,
        quality_tier: str | None = None,
    ) -> dict:
        """Create a multi-topic batch reusing a saved preset/brand kit and/or full look/caption options."""
        body: dict = {"name": name, "topics": topics}
        for key, value in (
            ("preset_id", preset_id),
            ("brand_kit_id", brand_kit_id),
            ("template", template),
            ("voice", voice),
            ("speed", speed),
            ("visuals", visuals),
            ("transition", transition),
            ("effects", effects),
            ("music", music),
            ("caption_style", caption_style),
            ("caption_font", caption_font),
            ("caption_emoji", caption_emoji),
            ("visual_style", visual_style),
            ("quality_tier", quality_tier),
        ):
            if value is not None:
                body[key] = value
        return self._check(self.http.post("/v1/batches", json=body))

    def create_job_with_options(
        self,
        topic: str,
        *,
        idempotency_key: str | None = None,
        template: str = "bold",
        script: str | None = None,
        voice: str | None = None,
        speed: float | None = None,
        transition: str | None = None,
        effects: bool | None = None,
        music: str | None = None,
        voiceover_upload_id: str | None = None,
        caption_style: str | None = None,
        caption_font: str | None = None,
        caption_emoji: bool | None = None,
        visuals: str | None = None,
        webhook_url: str | None = None,
        preset_id: str | None = None,
        brand_kit_id: str | None = None,
        visual_style: str | None = None,
        quality_tier: str | None = None,
    ) -> dict:
        """Queue one video job including optional `music` override (POST /v1/jobs)."""
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else {}
        options = {
            "visuals": visuals,
            "script": script,
            "voice": voice,
            "speed": speed,
            "transition": transition,
            "effects": effects,
            "music": music,
            "voiceover_upload_id": voiceover_upload_id,
            "caption_style": caption_style,
            "caption_font": caption_font,
            "caption_emoji": caption_emoji,
            "webhook_url": webhook_url,
            "preset_id": preset_id,
            "brand_kit_id": brand_kit_id,
            "visual_style": visual_style,
            "quality_tier": quality_tier,
        }
        body: dict = {"topic": topic, **{k: v for k, v in options.items() if v is not None}}
        if not ((preset_id or brand_kit_id) and template == "bold"):
            body["template"] = template
        return self._check(self.http.post("/v1/jobs", json=body, headers=headers))

    def template(self, template_id: str) -> dict:
        """Fetch one built-in or tenant custom template with preview metadata (GET /v1/templates/{id})."""
        return self._check(self._get(f"/v1/templates/{quote(str(template_id), safe='')}"))

    def create_template(self, payload: dict) -> dict:
        """Create a tenant-owned custom video template (POST /v1/templates)."""
        return self._check(self.http.post("/v1/templates", json=payload))

    def update_template(self, template_id: str, payload: dict) -> dict:
        """Update a tenant-owned custom video template (PATCH /v1/templates/{id})."""
        return self._check(self.http.patch(f"/v1/templates/{quote(str(template_id), safe='')}", json=payload))

    def delete_template(self, template_id: str) -> dict:
        """Delete a tenant-owned custom video template (DELETE /v1/templates/{id})."""
        return self._check(self.http.delete(f"/v1/templates/{quote(str(template_id), safe='')}"))

    def template_preview(self, template_id: str, dest: Path) -> Path:
        """Download the PNG preview frame for a built-in or custom template (GET /v1/templates/{id}/preview.png)."""
        r = self._get(f"/v1/templates/{quote(str(template_id), safe='')}/preview.png")
        if r.is_error:
            self._check(r)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(r.content)
        return dest

    # ---------- visual style presets & quality tiers (VS-08-012) ----------

    def visual_styles(self, *, origin: str | None = None) -> dict:
        """List built-in and tenant custom visual styles plus fal.ai quality tiers."""
        params = {"origin": origin} if origin is not None else None
        return self._check(self._get("/v1/visual-styles", params=params))

    def visual_style(self, style_id: str) -> dict:
        """Fetch one built-in or tenant-owned visual style preset by slug or UUID."""
        return self._check(self._get(f"/v1/visual-styles/{quote(str(style_id), safe='')}"))

    def create_visual_style(
        self,
        *,
        slug: str,
        name: str,
        prompt_suffix: str,
        description: str = "",
        negative_prompt: str | None = None,
        default_quality_tier: str | None = None,
    ) -> dict:
        """Create a tenant-owned custom visual style preset."""
        body: dict = {
            "slug": slug,
            "name": name,
            "description": description,
            "prompt_suffix": prompt_suffix,
        }
        if negative_prompt is not None:
            body["negative_prompt"] = negative_prompt
        if default_quality_tier is not None:
            body["default_quality_tier"] = default_quality_tier
        return self._check(self.http.post("/v1/visual-styles", json=body))

    def update_visual_style(self, style_id: str, **fields) -> dict:
        """Update a tenant-owned custom visual style preset."""
        return self._check(self.http.patch(f"/v1/visual-styles/{quote(str(style_id), safe='')}", json=fields))

    def delete_visual_style(self, style_id: str) -> dict:
        """Delete a tenant-owned custom visual style preset."""
        return self._check(self.http.delete(f"/v1/visual-styles/{quote(str(style_id), safe='')}"))

    # ---------- Auto B-roll (VS-08-003) ----------

    def broll_layouts(self) -> list[dict]:
        """List supported B-roll layouts and user-facing aliases (GET /v1/broll/layouts)."""
        return self._check(self._get("/v1/broll/layouts"))

    def plan_broll(
        self,
        upload_id: str,
        *,
        frequency: int = 40,
        default_layout: str = "cover",
        layout_cycle: list[str] | None = None,
        slot_ms: int = 2400,
        manual_inserts: list[dict] | None = None,
        words: list[dict] | None = None,
    ) -> dict:
        """Dry-run B-roll planner (POST /v1/broll/plan)."""
        body: dict = {
            "upload_id": str(upload_id),
            "frequency": frequency,
            "default_layout": default_layout,
            "slot_ms": slot_ms,
        }
        if layout_cycle is not None:
            body["layout_cycle"] = layout_cycle
        if manual_inserts is not None:
            body["manual_inserts"] = manual_inserts
        if words is not None:
            body["words"] = words
        return self._check(self.http.post("/v1/broll/plan", json=body))

    def create_broll_job(
        self,
        upload_id: str,
        *,
        frequency: int = 40,
        default_layout: str = "cover",
        layout_cycle: list[str] | None = None,
        slot_ms: int = 2400,
        manual_inserts: list[dict] | None = None,
        words: list[dict] | None = None,
        captions: list[dict] | None = None,
        burn_captions: bool = True,
        enable_procedural_fallback: bool = True,
        width: int = 1080,
        height: int = 1920,
        fps: int = 30,
        idempotency_key: str | None = None,
    ) -> dict:
        """Queue an uploaded-footage auto/manual B-roll compositing job (POST /v1/broll/jobs)."""
        body: dict = {
            "upload_id": str(upload_id),
            "frequency": frequency,
            "default_layout": default_layout,
            "slot_ms": slot_ms,
            "burn_captions": burn_captions,
            "enable_procedural_fallback": enable_procedural_fallback,
            "width": width,
            "height": height,
            "fps": fps,
        }
        if layout_cycle is not None:
            body["layout_cycle"] = layout_cycle
        if manual_inserts is not None:
            body["manual_inserts"] = manual_inserts
        if words is not None:
            body["words"] = words
        if captions is not None:
            body["captions"] = captions
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        return self._check(self.http.post("/v1/broll/jobs", json=body, headers=headers))

    def broll_manifest(self, job_id: str) -> dict:
        """Inspect inserted B-roll assets, hashes, and provenance for a finished job."""
        return self._check(self._get(f"/v1/broll/jobs/{quote(str(job_id), safe='')}/manifest"))

    # ---------- Scene editor (VS-08-004) ----------

    def job_scenes(self, job_id: str) -> dict:
        """List the ordered visual scenes, assets, timings, and captions of a succeeded video job."""
        return self._check(self.http.get(f"/v1/jobs/{quote(str(job_id), safe='')}/scenes"))

    def edit_job_scenes(
        self,
        job_id: str,
        ops: list[dict],
        *,
        idempotency_key: str | None = None,
    ) -> dict:
        """Apply atomic scene-level edits (reorder, replace, regenerate) to produce a child job."""
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        return self._check(
            self.http.post(
                f"/v1/jobs/{quote(str(job_id), safe='')}/scenes",
                json={"ops": ops},
                headers=headers,
            )
        )

    def job_versions(self, job_id: str) -> dict:
        """Return the ordered version history for a job and its edited child jobs."""
        return self._check(self.http.get(f"/v1/jobs/{quote(str(job_id), safe='')}/versions"))

    # ---------- team workspaces, invites, server-side sessions, OIDC SSO ----------

    def team_workspace(self) -> dict:
        """Fetch current workspace summary (role, member/invite/session counts, OIDC status)."""
        return self._check(self._get("/v1/team/workspace"))

    def team_members(self) -> list[dict]:
        """List members of the current workspace."""
        return self._check(self._get("/v1/team/members"))

    def team_member(self, user_id: str) -> dict:
        """Fetch one member of the current workspace."""
        return self._check(self._get(f"/v1/team/members/{quote(str(user_id), safe='')}"))

    def update_team_member(
        self,
        user_id: str,
        *,
        role: str | None = None,
        display_name: str | None = None,
    ) -> dict:
        """Update a workspace member's role or display name (owner only)."""
        body: dict = {}
        if role is not None:
            body["role"] = role
        if display_name is not None:
            body["display_name"] = display_name
        return self._check(self.http.patch(f"/v1/team/members/{quote(str(user_id), safe='')}", json=body))

    def remove_team_member(self, user_id: str) -> dict:
        """Remove a member from the current workspace and revoke their sessions (owner only)."""
        return self._check(self.http.delete(f"/v1/team/members/{quote(str(user_id), safe='')}"))

    def create_team_invite(
        self,
        email: str,
        *,
        role: str = "editor",
        expires_in_hours: int = 168,
    ) -> dict:
        """Invite a user by email to join the current workspace with a role (owner only)."""
        body = {"email": email, "role": role, "expires_in_hours": expires_in_hours}
        return self._check(self.http.post("/v1/team/invites", json=body))

    def team_invites(self, *, status: str | None = None) -> list[dict]:
        """List workspace email invites (owner only)."""
        params = {"status": status} if status is not None else None
        return self._check(self._get("/v1/team/invites", params=params))

    def team_invite(self, invite_id: str) -> dict:
        """Fetch one workspace invite (owner only)."""
        return self._check(self._get(f"/v1/team/invites/{quote(str(invite_id), safe='')}"))

    def revoke_team_invite(self, invite_id: str) -> dict:
        """Revoke a pending workspace invite (owner only)."""
        return self._check(self.http.delete(f"/v1/team/invites/{quote(str(invite_id), safe='')}"))

    def accept_team_invite(
        self,
        token: str,
        *,
        password: str | None = None,
        display_name: str | None = None,
        mint_api_key: bool = False,
    ) -> dict:
        """Accept a workspace email invitation token."""
        body: dict = {"token": token, "mint_api_key": mint_api_key}
        if password is not None:
            body["password"] = password
        if display_name is not None:
            body["display_name"] = display_name
        return self._check(self.http.post("/v1/auth/invites/accept", json=body))

    def create_auth_session(self) -> dict:
        """Exchange the current Bearer API key or session for a server-side session cookie."""
        return self._check(self.http.post("/v1/auth/sessions"))

    def auth_sessions(self, *, user_id: str | None = None, include_revoked: bool = False) -> list[dict]:
        """List server-side sessions in the current workspace."""
        params: dict[str, str] = {}
        if user_id is not None:
            params["user_id"] = str(user_id)
        if include_revoked:
            params["include_revoked"] = "true"
        return self._check(self._get("/v1/auth/sessions", params=params or None))

    def revoke_auth_session(self, session_id: str) -> dict:
        """Revoke one server-side session by id."""
        return self._check(self.http.delete(f"/v1/auth/sessions/{quote(str(session_id), safe='')}"))

    def revoke_all_auth_sessions(self, *, user_id: str | None = None, all_tenant: bool = False) -> dict:
        """Revoke all server-side sessions for the caller, a user, or the whole workspace (owner)."""
        body: dict = {"all_tenant": all_tenant}
        if user_id is not None:
            body["user_id"] = str(user_id)
        return self._check(self.http.post("/v1/auth/sessions/revoke-all", json=body))

    def auth_workspaces(self) -> list[dict]:
        """List all workspaces the authenticated user belongs to."""
        return self._check(self._get("/v1/auth/workspaces"))

    def switch_auth_workspace(self, tenant_id: str) -> dict:
        """Switch the active workspace for a multi-workspace user session."""
        return self._check(self.http.post("/v1/auth/sessions/switch", json={"tenant_id": str(tenant_id)}))

    def team_oidc_config(self) -> dict:
        """Read this workspace's OIDC SSO configuration (owner only; secret is never returned)."""
        return self._check(self._get("/v1/team/sso/oidc"))

    def set_team_oidc_config(self, body: dict) -> dict:
        """Create or update this workspace's OIDC SSO configuration (business plan, owner only)."""
        return self._check(self.http.put("/v1/team/sso/oidc", json=body))

    def delete_team_oidc_config(self) -> None:
        """Delete this workspace's OIDC SSO configuration (owner only)."""
        r = self.http.delete("/v1/team/sso/oidc")
        if r.is_error:
            self._check(r)

    def start_oidc_login(
        self,
        slug: str,
        *,
        return_to: str | None = None,
        redirect_uri: str | None = None,
    ) -> dict:
        """Initiate an OIDC PKCE login flow for a business-plan workspace."""
        body: dict = {}
        if return_to is not None:
            body["return_to"] = return_to
        if redirect_uri is not None:
            body["redirect_uri"] = redirect_uri
        return self._check(self.http.post(f"/v1/auth/oidc/{quote(slug, safe='')}/start", json=body))

    def complete_oidc_callback(
        self,
        slug: str,
        *,
        code: str,
        state: str,
        mint_api_key: bool = False,
    ) -> dict:
        """Complete an OIDC PKCE callback and mint a server-side session."""
        body = {"code": code, "state": state, "mint_api_key": mint_api_key}
        return self._check(self.http.post(f"/v1/auth/oidc/{quote(slug, safe='')}/callback", json=body))

    # ---------- Social publishing additions (VS-09-001) ----------

    def social_account(self, channel_id: str, platform: str) -> dict:
        """Inspect one connected social platform account on a channel (never returns a token)."""
        return self._check(
            self._get(f"/v1/channels/{quote(str(channel_id), safe='')}/platforms/{quote(str(platform), safe='')}")
        )

    # ---------- Post analytics sync & experiment metrics (VS-09-002) ----------

    def post_analytics(self, *, days: int = 30, platform: str | None = None) -> dict:
        """Per-post views, watch time, engagement, and honest CTR across YouTube, TikTok, and Instagram."""
        params: dict[str, object] = {"days": days}
        if platform is not None:
            params["platform"] = platform
        return self._check(self._get("/v1/analytics/posts", params=params))

    def post_analytics_item(self, publication_id: str, *, days: int = 30) -> dict:
        """Aggregated and daily metrics for one published post owned by this tenant."""
        return self._check(
            self._get(f"/v1/analytics/posts/{quote(str(publication_id), safe='')}", params={"days": days})
        )

    def sync_post_analytics(self, body: dict) -> dict:
        """Pull daily metrics from YouTube/TikTok/Instagram for this tenant's published posts."""
        return self._check(self.http.post("/v1/analytics/posts/sync", json=body))

    def experiment_publications(self, experiment_id: str) -> dict:
        """List published posts linked to an experiment's variants with their synced metrics."""
        return self._check(self._get(f"/v1/experiments/{quote(str(experiment_id), safe='')}/publications"))

    def bind_experiment_publication(self, experiment_id: str, body: dict) -> dict:
        """Bind a tenant publication to one variant of an A/B experiment."""
        return self._check(
            self.http.post(f"/v1/experiments/{quote(str(experiment_id), safe='')}/publications", json=body)
        )

    def sync_experiment_analytics(self, experiment_id: str, body: dict) -> dict:
        """Pull platform analytics for an experiment's published variants into A/B observations."""
        return self._check(
            self.http.post(f"/v1/experiments/{quote(str(experiment_id), safe='')}/sync-analytics", json=body)
        )

    # ---------- Repeatable Playwright demo capture (VS-12-006) ----------

    def demo_capture_fixture(self, *, seed: int = 42) -> dict:
        """Build a deterministic synthetic demo fixture via POST /v1/demo-captures/fixture."""
        return self._check(self.http.post("/v1/demo-captures/fixture", json={"seed": seed}))

    def demo_capture_script(
        self,
        *,
        seed: int = 42,
        plan: dict | None = None,
        step_duration_ms: int = 2000,
    ) -> dict:
        """Generate a repeatable Playwright .mjs capture runner via POST /v1/demo-captures/script."""
        body: dict[str, object] = {"seed": seed, "step_duration_ms": step_duration_ms}
        if plan is not None:
            body["plan"] = plan
        return self._check(self.http.post("/v1/demo-captures/script", json=body))

    def demo_capture_plan_crop(
        self,
        boxes: list[dict],
        *,
        src_width: int = 1920,
        src_height: int = 1080,
        dst_width: int = 1080,
        dst_height: int = 1920,
        safe_margin_px: int = 48,
    ) -> dict:
        """Compute control-tracked vertical crop windows via POST /v1/demo-captures/plan-crop."""
        body: dict[str, object] = {
            "boxes": list(boxes),
            "src_width": src_width,
            "src_height": src_height,
            "dst_width": dst_width,
            "dst_height": dst_height,
            "safe_margin_px": safe_margin_px,
        }
        return self._check(self.http.post("/v1/demo-captures/plan-crop", json=body))

    def demo_capture_run(
        self,
        *,
        seed: int = 42,
        plan: dict | None = None,
        run_id: str | None = None,
        step_duration_ms: int = 2000,
        render_landscape: bool = True,
        safe_margin_px: int = 48,
        timeout_s: float = 180.0,
    ) -> dict:
        """Execute a repeatable synthetic demo capture pipeline via POST /v1/demo-captures/runs."""
        body: dict[str, object] = {
            "seed": seed,
            "step_duration_ms": step_duration_ms,
            "render_landscape": render_landscape,
            "safe_margin_px": safe_margin_px,
        }
        if plan is not None:
            body["plan"] = plan
        if run_id is not None:
            body["run_id"] = run_id
        return self._check(self.http.post("/v1/demo-captures/runs", json=body, timeout=max(timeout_s, 30.0)))

    def demo_capture_runs(self, *, limit: int = 50, offset: int = 0) -> list[dict]:
        """List owned demo capture runs via GET /v1/demo-captures/runs."""
        return self._check(self._get("/v1/demo-captures/runs", params={"limit": limit, "offset": offset}))

    def demo_capture_get_run(self, run_id: str) -> dict:
        """Inspect one owned demo capture run via GET /v1/demo-captures/runs/{run_id}."""
        return self._check(self._get(f"/v1/demo-captures/runs/{quote(str(run_id), safe='')}"))

    def demo_capture_timeline(self, run_id: str, *, variant: str = "vertical") -> dict:
        """Read canonical Timeline JSON (with Asset Provenance) via GET /v1/demo-captures/runs/{run_id}/timeline."""
        return self._check(
            self._get(
                f"/v1/demo-captures/runs/{quote(str(run_id), safe='')}/timeline",
                params={"variant": variant},
            )
        )

    def demo_capture_verify(self, run_id: str) -> dict:
        """Read ffprobe/audio/caption/control verification report via GET /v1/demo-captures/runs/{run_id}/verify."""
        return self._check(self._get(f"/v1/demo-captures/runs/{quote(str(run_id), safe='')}/verify"))

    def demo_capture_download_artifact(self, run_id: str, artifact_name: str, dest: Path) -> Path:
        """Download one verified artifact from an owned demo capture run."""
        url = f"/v1/demo-captures/runs/{quote(str(run_id), safe='')}/artifacts/{quote(str(artifact_name), safe='')}"
        dest_path = Path(dest)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        with self.http.stream("GET", url) as r:
            if r.is_error:
                r.read()
                self._check(r)
            part = dest_path.with_suffix(dest_path.suffix + ".part")
            with part.open("wb") as handle:
                for chunk in r.iter_bytes():
                    handle.write(chunk)
            part.replace(dest_path)
        return dest_path

    # ---------- General research sources & originality checks (VS-12-005) ----------

    def fetch_research_sources(
        self,
        url: str,
        *,
        kind: str = "web_page",
        allowed_domains: list[str] | None = None,
        channel_id: str | None = None,
        source_id: str | None = None,
        max_bytes: int | None = None,
        max_redirects: int | None = None,
        timeout_s: float | None = None,
        max_entries: int | None = None,
    ) -> dict:
        """Fetch an approved web page or RSS/Atom feed via POST /v1/research/sources/fetch."""
        body: dict[str, object] = {"url": url, "kind": kind}
        if allowed_domains:
            body["allowed_domains"] = list(allowed_domains)
        if channel_id is not None:
            body["channel_id"] = str(channel_id)
        if source_id is not None:
            body["source_id"] = source_id
        if max_bytes is not None:
            body["max_bytes"] = max_bytes
        if max_redirects is not None:
            body["max_redirects"] = max_redirects
        if timeout_s is not None:
            body["timeout_s"] = timeout_s
        if max_entries is not None:
            body["max_entries"] = max_entries
        return self._check(self.http.post("/v1/research/sources/fetch", json=body))

    def list_research_sources(
        self,
        *,
        channel_id: str | None = None,
        kind: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict]:
        """List stored tenant research sources via GET /v1/research/sources."""
        params: dict[str, object] = {"limit": limit, "offset": offset}
        if channel_id is not None:
            params["channel_id"] = str(channel_id)
        if kind is not None:
            params["kind"] = kind
        return self._check(self._get("/v1/research/sources", params=params))

    def get_research_source(self, source_ref: str) -> dict:
        """Fetch one stored tenant research source (including body) via GET /v1/research/sources/{ref}."""
        return self._check(self._get(f"/v1/research/sources/{quote(str(source_ref), safe='')}"))

    def delete_research_source(self, source_ref: str) -> dict:
        """Delete a stored tenant research source via DELETE /v1/research/sources/{ref}."""
        r = self.http.delete(f"/v1/research/sources/{quote(str(source_ref), safe='')}")
        if r.status_code == 204:
            return {"deleted": True, "source_ref": str(source_ref)}
        return self._check(r)

    def verify_research_claims(
        self,
        claims: list[dict],
        *,
        source_ids: list[str] | None = None,
        sources: list[dict] | None = None,
        strict: bool = False,
    ) -> dict:
        """Verify claim-to-source links (excerpts, checksums, retrieval time) via POST /v1/research/claims/verify."""
        body: dict[str, object] = {"claims": list(claims), "strict": strict}
        if source_ids:
            body["source_ids"] = list(source_ids)
        if sources:
            body["sources"] = list(sources)
        return self._check(self.http.post("/v1/research/claims/verify", json=body))

    def check_research_originality(
        self,
        *,
        title: str,
        script_body: str,
        hook: str = "",
        claims: list[str] | None = None,
        channel_id: str | None = None,
        history_limit: int | None = None,
        history: list[dict] | None = None,
        source_ids: list[str] | None = None,
        sources: list[dict] | None = None,
        thresholds: dict | None = None,
        strict: bool = False,
    ) -> dict:
        """Check script originality vs channel history and source documents via POST /v1/research/originality/check."""
        body: dict[str, object] = {
            "title": title,
            "hook": hook,
            "script_body": script_body,
            "strict": strict,
        }
        if claims:
            body["claims"] = list(claims)
        if channel_id is not None:
            body["channel_id"] = str(channel_id)
        if history_limit is not None:
            body["history_limit"] = history_limit
        if history:
            body["history"] = list(history)
        if source_ids:
            body["source_ids"] = list(source_ids)
        if sources:
            body["sources"] = list(sources)
        if thresholds:
            body["thresholds"] = dict(thresholds)
        return self._check(self.http.post("/v1/research/originality/check", json=body))

    # ---------- Multi-speaker podcast/dialogue & AI news scripts (VS-10-011) ----------

    def dialogue_voices(self) -> dict:
        """List valid speaker voices and default speaker presets for dialogue/news scripts."""
        return self._check(self._get("/v1/dialogues/voices"))

    def create_dialogue(
        self,
        topic: str,
        *,
        mode: str = "dialogue",
        title: str | None = None,
        speakers: list[dict] | None = None,
        turns: list[dict] | None = None,
        markup: str | None = None,
        sources: list[dict] | None = None,
        feed_urls: list[str] | None = None,
        turn_count: int | None = None,
    ) -> dict:
        """Create a multi-speaker podcast/dialogue or source-cited AI news script (POST /v1/dialogues)."""
        body: dict[str, object] = {"topic": topic, "mode": mode}
        if title is not None:
            body["title"] = title
        if speakers is not None:
            body["speakers"] = speakers
        if turns is not None:
            body["turns"] = turns
        if markup is not None:
            body["markup"] = markup
        if sources is not None:
            body["sources"] = sources
        if feed_urls is not None:
            body["feed_urls"] = feed_urls
        if turn_count is not None:
            body["turn_count"] = turn_count
        return self._check(self.http.post("/v1/dialogues", json=body))

    def dialogues(self, *, mode: str | None = None, limit: int = 50) -> list:
        """List this tenant's dialogue/news scripts, newest first (GET /v1/dialogues)."""
        params: dict[str, object] = {"limit": limit}
        if mode is not None:
            params["mode"] = mode
        return self._check(self._get("/v1/dialogues", params=params))

    def dialogue(self, dialogue_id: str) -> dict:
        """Read one dialogue/news script by UUID (GET /v1/dialogues/{id})."""
        return self._check(self._get(f"/v1/dialogues/{quote(str(dialogue_id), safe='')}"))

    def update_dialogue(
        self,
        dialogue_id: str,
        *,
        title: str | None = None,
        speakers: list[dict] | None = None,
        turns: list[dict] | None = None,
        markup: str | None = None,
        sources: list[dict] | None = None,
    ) -> dict:
        """Edit a dialogue/news script before rendering (PATCH /v1/dialogues/{id})."""
        body: dict[str, object] = {}
        if title is not None:
            body["title"] = title
        if speakers is not None:
            body["speakers"] = speakers
        if turns is not None:
            body["turns"] = turns
        if markup is not None:
            body["markup"] = markup
        if sources is not None:
            body["sources"] = sources
        return self._check(self.http.patch(f"/v1/dialogues/{quote(str(dialogue_id), safe='')}", json=body))

    def delete_dialogue(self, dialogue_id: str) -> None:
        """Delete a dialogue/news script (DELETE /v1/dialogues/{id})."""
        r = self.http.delete(f"/v1/dialogues/{quote(str(dialogue_id), safe='')}")
        if r.status_code != 204:
            self._check(r)

    def render_dialogue(
        self,
        dialogue_id: str,
        *,
        template: str | None = None,
        transition: str | None = None,
        effects: bool | None = None,
        visuals: str | None = None,
        caption_style: str | None = None,
        caption_font: str | None = None,
        caption_emoji: bool | None = None,
        show_speaker_labels: bool | None = None,
    ) -> dict:
        """Queue a multi-speaker video render job for a dialogue/news script (POST /v1/dialogues/{id}/render)."""
        body: dict[str, object] = {}
        for k, v in (
            ("template", template),
            ("transition", transition),
            ("effects", effects),
            ("visuals", visuals),
            ("caption_style", caption_style),
            ("caption_font", caption_font),
            ("caption_emoji", caption_emoji),
            ("show_speaker_labels", show_speaker_labels),
        ):
            if v is not None:
                body[k] = v
        return self._check(self.http.post(f"/v1/dialogues/{quote(str(dialogue_id), safe='')}/render", json=body))

    def export_capabilities(self) -> dict:
        """Return this tenant's plan-scoped export resolutions (1080p/1440p/2160p), fps, presets, and duration caps."""
        return self._check(self._get("/v1/exports/capabilities"))

    # ---------- Motion-graphics scenes (VS-10-009) ----------

    def list_motion_graphics_templates(self) -> dict:
        """List all bundled motion-graphics templates and variants (GET /v1/motion-graphics/templates)."""
        return self._check(self._get("/v1/motion-graphics/templates"))

    def get_motion_graphics_template(self, template_id: str) -> dict:
        """Inspect one bundled motion-graphics template schema (GET /v1/motion-graphics/templates/{id})."""
        return self._check(self._get(f"/v1/motion-graphics/templates/{quote(str(template_id), safe='')}"))

    def validate_motion_graphics_spec(self, spec: dict) -> dict:
        """Validate a motion-graphics scene spec without persisting (POST /v1/motion-graphics/validate)."""
        return self._check(self.http.post("/v1/motion-graphics/validate", json=spec))

    def create_motion_graphics_scene(
        self,
        name: str,
        spec: dict,
        *,
        description: str | None = None,
    ) -> dict:
        """Create a tenant-scoped motion-graphics scene (POST /v1/motion-graphics/scenes)."""
        body: dict[str, object] = {"name": name, "spec": spec}
        if description is not None:
            body["description"] = description
        return self._check(self.http.post("/v1/motion-graphics/scenes", json=body))

    def list_motion_graphics_scenes(
        self,
        *,
        template: str | None = None,
        limit: int = 50,
    ) -> list[dict]:
        """List this tenant's saved motion-graphics scenes (GET /v1/motion-graphics/scenes)."""
        params: dict[str, object] = {"limit": limit}
        if template is not None:
            params["template"] = template
        return self._check(self._get("/v1/motion-graphics/scenes", params=params))

    def get_motion_graphics_scene(self, scene_id: str) -> dict:
        """Fetch one tenant-owned motion-graphics scene (GET /v1/motion-graphics/scenes/{id})."""
        return self._check(self._get(f"/v1/motion-graphics/scenes/{quote(str(scene_id), safe='')}"))

    def update_motion_graphics_scene(
        self,
        scene_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        spec: dict | None = None,
    ) -> dict:
        """Update a saved motion-graphics scene (PATCH /v1/motion-graphics/scenes/{id})."""
        body: dict[str, object] = {}
        if name is not None:
            body["name"] = name
        if description is not None:
            body["description"] = description
        if spec is not None:
            body["spec"] = spec
        return self._check(self.http.patch(f"/v1/motion-graphics/scenes/{quote(str(scene_id), safe='')}", json=body))

    def delete_motion_graphics_scene(self, scene_id: str) -> None:
        """Delete a tenant-owned motion-graphics scene and its artifacts (DELETE /v1/motion-graphics/scenes/{id})."""
        resp = self.http.delete(f"/v1/motion-graphics/scenes/{quote(str(scene_id), safe='')}")
        if resp.status_code != 204:
            self._check(resp)

    def preview_motion_graphics_scene(
        self,
        scene_id: str,
        *,
        t_s: float | None = None,
        include_png_b64: bool = False,
    ) -> dict:
        """Render a single PNG preview frame for a saved scene (POST /v1/motion-graphics/scenes/{id}/preview)."""
        body: dict[str, object] = {"include_png_b64": include_png_b64}
        if t_s is not None:
            body["t_s"] = t_s
        return self._check(
            self.http.post(f"/v1/motion-graphics/scenes/{quote(str(scene_id), safe='')}/preview", json=body)
        )

    def render_motion_graphics_scene(
        self,
        scene_id: str,
        *,
        renderer: str | None = None,
        audio_cue: str | None = None,
    ) -> dict:
        """Render a saved motion-graphics scene to an H.264+AAC MP4 (POST /v1/motion-graphics/scenes/{id}/render)."""
        body: dict[str, object] = {}
        if renderer is not None:
            body["renderer"] = renderer
        if audio_cue is not None:
            body["audio_cue"] = audio_cue
        return self._check(
            self.http.post(f"/v1/motion-graphics/scenes/{quote(str(scene_id), safe='')}/render", json=body)
        )

    def download_motion_graphics_artifact(self, scene_id: str, filename: str, dest: Path) -> Path:
        """Download a rendered motion-graphics artifact (output.mp4 or preview.png) to disk."""
        url = f"/v1/motion-graphics/scenes/{quote(str(scene_id), safe='')}/artifacts/{quote(str(filename), safe='')}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        with self.http.stream("GET", url) as resp:
            if resp.status_code >= 400:
                resp.read()
                self._check(resp)
            with dest.open("wb") as handle:
                for chunk in resp.iter_bytes():
                    handle.write(chunk)
        return dest

    # ---------- Example gallery & remixable sample projects (VS-09-006) ----------

    def gallery_samples(self, *, category: str | None = None, template_id: str | None = None) -> list[dict]:
        """List curated first-party gallery samples with provenance (GET /v1/gallery/samples)."""
        params: dict[str, str] = {}
        if category is not None:
            params["category"] = category
        if template_id is not None:
            params["template_id"] = template_id
        return self._check(self._get("/v1/gallery/samples", params=params or None))

    def gallery_sample(self, sample_id: str) -> dict:
        """Inspect one curated first-party gallery sample (GET /v1/gallery/samples/{sample_id})."""
        return self._check(self._get(f"/v1/gallery/samples/{quote(str(sample_id), safe='')}"))

    def download_gallery_poster(self, sample_id: str, dest: Path) -> Path:
        """Download deterministic 540x960 poster PNG for a gallery sample (GET /v1/gallery/samples/{id}/poster.png)."""
        target = Path(dest)
        target.parent.mkdir(parents=True, exist_ok=True)
        with self.http.stream(
            "GET", f"/v1/gallery/samples/{quote(str(sample_id), safe='')}/poster.png", timeout=120
        ) as r:
            if r.is_error:
                r.read()
                self._check(r)
            with target.open("wb") as fh:
                for chunk in r.iter_bytes():
                    fh.write(chunk)
        return target

    def download_gallery_sample_video(self, sample_id: str, dest: Path) -> Path:
        """Download verified 1080x1920 sample MP4 (GET /v1/gallery/samples/{sample_id}/video)."""
        target = Path(dest)
        target.parent.mkdir(parents=True, exist_ok=True)
        with self.http.stream("GET", f"/v1/gallery/samples/{quote(str(sample_id), safe='')}/video", timeout=300) as r:
            if r.is_error:
                r.read()
                self._check(r)
            with target.open("wb") as fh:
                for chunk in r.iter_bytes():
                    fh.write(chunk)
        return target

    def gallery_prefill(
        self,
        sample_id: str,
        *,
        topic: str | None = None,
        template: str | None = None,
        voice: str | None = None,
    ) -> dict:
        """Build a 'Use this' prefill payload from a gallery sample (POST /v1/gallery/samples/{id}/prefill)."""
        body: dict[str, object] = {}
        if topic is not None:
            body["topic"] = topic
        if template is not None:
            body["template"] = template
        if voice is not None:
            body["voice"] = voice
        return self._check(self.http.post(f"/v1/gallery/samples/{quote(str(sample_id), safe='')}/prefill", json=body))

    def create_gallery_remix(
        self,
        sample_id: str,
        *,
        title: str | None = None,
        topic: str | None = None,
        template: str | None = None,
        voice: str | None = None,
        script: str | None = None,
    ) -> dict:
        """Create a tenant-isolated remix draft from a gallery sample (POST /v1/gallery/remixes)."""
        body: dict[str, object] = {"sample_id": sample_id}
        if title is not None:
            body["title"] = title
        if topic is not None:
            body["topic"] = topic
        if template is not None:
            body["template"] = template
        if voice is not None:
            body["voice"] = voice
        if script is not None:
            body["script"] = script
        return self._check(self.http.post("/v1/gallery/remixes", json=body))

    def gallery_remixes(self) -> list[dict]:
        """List remix drafts owned by the authenticated tenant (GET /v1/gallery/remixes)."""
        return self._check(self._get("/v1/gallery/remixes"))

    def gallery_remix(self, remix_id: str) -> dict:
        """Inspect one owned remix draft (GET /v1/gallery/remixes/{remix_id})."""
        return self._check(self._get(f"/v1/gallery/remixes/{quote(str(remix_id), safe='')}"))

    def update_gallery_remix(
        self,
        remix_id: str,
        *,
        title: str | None = None,
        topic: str | None = None,
        template: str | None = None,
        voice: str | None = None,
        script: str | None = None,
        scenes: list[dict] | None = None,
    ) -> dict:
        """Update an owned remix draft (PATCH /v1/gallery/remixes/{remix_id})."""
        body: dict[str, object] = {}
        if title is not None:
            body["title"] = title
        if topic is not None:
            body["topic"] = topic
        if template is not None:
            body["template"] = template
        if voice is not None:
            body["voice"] = voice
        if script is not None:
            body["script"] = script
        if scenes is not None:
            body["scenes"] = scenes
        return self._check(self.http.patch(f"/v1/gallery/remixes/{quote(str(remix_id), safe='')}", json=body))

    def delete_gallery_remix(self, remix_id: str) -> dict:
        """Delete an owned remix draft (DELETE /v1/gallery/remixes/{remix_id})."""
        return self._check(self.http.delete(f"/v1/gallery/remixes/{quote(str(remix_id), safe='')}"))

    def render_gallery_remix(self, remix_id: str) -> dict:
        """Render an owned remix draft to a verified 1080x1920 MP4 (POST /v1/gallery/remixes/{id}/render)."""
        return self._check(self.http.post(f"/v1/gallery/remixes/{quote(str(remix_id), safe='')}/render", timeout=300))

    def download_gallery_remix_video(self, remix_id: str, dest: Path) -> Path:
        """Download rendered MP4 for an owned remix draft (GET /v1/gallery/remixes/{remix_id}/video)."""
        target = Path(dest)
        target.parent.mkdir(parents=True, exist_ok=True)
        with self.http.stream("GET", f"/v1/gallery/remixes/{quote(str(remix_id), safe='')}/video", timeout=300) as r:
            if r.is_error:
                r.read()
                self._check(r)
            with target.open("wb") as fh:
                for chunk in r.iter_bytes():
                    fh.write(chunk)
        return target

    def gallery_remix_verify(self, remix_id: str) -> dict:
        """Fetch verification & provenance report for an owned rendered remix (GET /v1/gallery/remixes/{id}/verify)."""
        return self._check(self._get(f"/v1/gallery/remixes/{quote(str(remix_id), safe='')}/verify"))

    # ---------- Automation integrations & REST Hook subscriptions (VS-09-003) ----------

    def integration_connectors(self) -> dict:
        """List supported automation connectors (Zapier, Make, n8n), events, and parity status."""
        return self._check(self._get("/v1/integrations/connectors"))

    def integration_connector(self, connector: str, *, base_url: str | None = None) -> dict:
        """Export one schema-validated connector descriptor (zapier, make, or n8n)."""
        params = {"base_url": base_url} if base_url else None
        return self._check(self._get(f"/v1/integrations/connectors/{quote(str(connector), safe='')}", params=params))

    def validate_integration_connectors(self, *, base_url: str | None = None) -> dict:
        """Validate all connector descriptors against this server's templates and voices."""
        body: dict[str, object] = {}
        if base_url is not None:
            body["base_url"] = base_url
        return self._check(self.http.post("/v1/integrations/connectors/validate", json=body))

    def verify_integration_webhook(
        self,
        *,
        signature: str,
        body: str,
        tolerance_s: int = 300,
    ) -> dict:
        """Verify an X-VS-Signature header and raw JSON payload against this tenant's signing secret."""
        payload = {"signature": signature, "body": body, "tolerance_s": tolerance_s}
        return self._check(self.http.post("/v1/integrations/webhooks/verify", json=payload))

    def webhook_subscriptions(self, *, connector: str | None = None) -> list[dict]:
        """List this tenant's active REST Hook subscriptions, optionally filtered by connector."""
        params = {"connector": connector} if connector else None
        return self._check(self._get("/v1/webhooks/subscriptions", params=params))

    def webhook_subscription(self, subscription_id: str) -> dict:
        """Inspect one owned REST Hook subscription."""
        return self._check(self._get(f"/v1/webhooks/subscriptions/{quote(str(subscription_id), safe='')}"))

    def create_webhook_subscription(
        self,
        *,
        connector: str,
        target_url: str,
        events: list[str] | None = None,
    ) -> dict:
        """Register a tenant-owned REST Hook subscription for Zapier, Make, or n8n."""
        payload: dict[str, object] = {"connector": connector, "target_url": target_url}
        if events is not None:
            payload["events"] = list(events)
        return self._check(self.http.post("/v1/webhooks/subscriptions", json=payload))

    def delete_webhook_subscription(self, subscription_id: str) -> dict:
        """Unsubscribe / deactivate one owned REST Hook subscription."""
        return self._check(self.http.delete(f"/v1/webhooks/subscriptions/{quote(str(subscription_id), safe='')}"))

    def webhook_subscription_deliveries(self, subscription_id: str) -> list[dict]:
        """List sanitized delivery records for one owned REST Hook subscription."""
        return self._check(self._get(f"/v1/webhooks/subscriptions/{quote(str(subscription_id), safe='')}/deliveries"))

    def test_webhook_subscription(self, subscription_id: str) -> dict:
        """Dispatch a signed synthetic test event to one owned REST Hook subscription."""
        return self._check(self.http.post(f"/v1/webhooks/subscriptions/{quote(str(subscription_id), safe='')}/test"))

    # ---------- Trend & idea research / Intel (VS-09-008) ----------

    def intel_trends_create(
        self,
        queries: list[str],
        *,
        per_query: int = 25,
        min_views: int = 10_000,
        shorts: str = "include",
        max_topics: int = 10,
        channel_id: str | None = None,
    ) -> dict:
        """Run official-source trend and topic research (POST /v1/intel/trends)."""
        body: dict[str, object] = {
            "queries": list(queries),
            "per_query": per_query,
            "min_views": min_views,
            "shorts": shorts,
            "max_topics": max_topics,
        }
        if channel_id is not None:
            body["channel_id"] = str(channel_id)
        return self._check(self.http.post("/v1/intel/trends", json=body))

    def intel_trends_list(self) -> list[dict]:
        """List saved trend research reports for this tenant (GET /v1/intel/trends)."""
        return self._check(self._get("/v1/intel/trends"))

    def intel_trends_get(self, report_id: str) -> dict:
        """Inspect one saved trend research report (GET /v1/intel/trends/{report_id})."""
        return self._check(self._get(f"/v1/intel/trends/{quote(str(report_id), safe='')}"))

    def intel_trends_delete(self, report_id: str) -> None:
        """Delete one saved trend research report (DELETE /v1/intel/trends/{report_id})."""
        r = self.http.delete(f"/v1/intel/trends/{quote(str(report_id), safe='')}")
        if r.is_error:
            self._check(r)

    def intel_outliers_create(
        self,
        queries: list[str],
        *,
        per_query: int = 25,
        min_views: int = 100_000,
        shorts: str = "include",
    ) -> dict:
        """Discover YouTube outlier videos outperforming their channel median (POST /v1/intel/outliers)."""
        body: dict[str, object] = {
            "queries": list(queries),
            "per_query": per_query,
            "min_views": min_views,
            "shorts": shorts,
        }
        return self._check(self.http.post("/v1/intel/outliers", json=body))

    def intel_outliers_list(self) -> list[dict]:
        """List saved YouTube outlier reports for this tenant (GET /v1/intel/outliers)."""
        return self._check(self._get("/v1/intel/outliers"))

    def intel_outliers_get(self, report_id: str) -> dict:
        """Inspect one saved YouTube outlier report (GET /v1/intel/outliers/{report_id})."""
        return self._check(self._get(f"/v1/intel/outliers/{quote(str(report_id), safe='')}"))

    def intel_outliers_delete(self, report_id: str) -> None:
        """Delete one saved YouTube outlier report (DELETE /v1/intel/outliers/{report_id})."""
        r = self.http.delete(f"/v1/intel/outliers/{quote(str(report_id), safe='')}")
        if r.is_error:
            self._check(r)

    def intel_reference(self, url: str) -> dict:
        """Inspect one YouTube reference video's metadata and parsed chapters (GET /v1/intel/reference)."""
        return self._check(self._get("/v1/intel/reference", params={"url": url}))

    def intel_quota(self) -> dict:
        """Return this tenant's daily YouTube Data API quota usage (GET /v1/intel/quota)."""
        return self._check(self._get("/v1/intel/quota"))

    def intel_youtube_key_set(self, api_key: str | None) -> None:
        """Store or clear this tenant's sealed YouTube Data API key (PUT /v1/intel/youtube-key)."""
        r = self.http.put("/v1/intel/youtube-key", json={"api_key": api_key})
        if r.is_error:
            self._check(r)

    # ---------- public tools (VS-09-005) ----------

    def public_tools_catalog(self) -> dict:
        """Fetch the unauthenticated public tools catalog, rate limits, and media-rights policy."""
        return self._check(self._get("/v1/public-tools"))

    def public_tool_script(
        self,
        topic: str,
        *,
        target_duration_s: int = 45,
        tone: str = "bold",
        template_id: str | None = None,
        audience: str = "general creators",
    ) -> dict:
        """Generate a structured 9:16 script via POST /v1/public-tools/script."""
        body: dict = {
            "topic": topic,
            "target_duration_s": target_duration_s,
            "tone": tone,
            "audience": audience,
        }
        if template_id is not None:
            body["template_id"] = template_id
        return self._check(self.http.post("/v1/public-tools/script", json=body))

    def public_tool_hooks(
        self,
        topic: str,
        *,
        count: int = 5,
        angles: list[str] | None = None,
    ) -> dict:
        """Generate 1-10 multi-angle 3-second viral hooks via POST /v1/public-tools/hooks."""
        body: dict = {"topic": topic, "count": count}
        if angles is not None:
            body["angles"] = list(angles)
        return self._check(self.http.post("/v1/public-tools/hooks", json=body))

    def public_tool_safe_zone_check(
        self,
        *,
        overlay_boxes: list[dict] | None = None,
        image_path: Path | None = None,
        image_base64: str | None = None,
        platforms: list[str] | None = None,
        pixel_danger_threshold: float = 0.025,
    ) -> dict:
        """Check 9:16 overlay boxes and/or a frame image via POST /v1/public-tools/safe-zone/check."""
        import base64

        body: dict = {"pixel_danger_threshold": pixel_danger_threshold}
        if overlay_boxes is not None:
            body["overlay_boxes"] = list(overlay_boxes)
        if image_path is not None:
            body["image_base64"] = base64.b64encode(Path(image_path).read_bytes()).decode("ascii")
        elif image_base64 is not None:
            body["image_base64"] = image_base64
        if platforms is not None:
            body["platforms"] = list(platforms)
        return self._check(self.http.post("/v1/public-tools/safe-zone/check", json=body, timeout=60))

    def public_tool_safe_zone_guide(
        self,
        out_path: Path,
        *,
        overlay_boxes: list[dict] | None = None,
        image_path: Path | None = None,
        image_base64: str | None = None,
        platforms: list[str] | None = None,
    ) -> dict:
        """Render and save a 1080x1920 annotated safe-zone guide PNG via POST /v1/public-tools/safe-zone/guide.png."""
        import base64

        body: dict = {}
        if overlay_boxes is not None:
            body["overlay_boxes"] = list(overlay_boxes)
        if image_path is not None:
            body["image_base64"] = base64.b64encode(Path(image_path).read_bytes()).decode("ascii")
        elif image_base64 is not None:
            body["image_base64"] = image_base64
        if platforms is not None:
            body["platforms"] = list(platforms)
        resp = self.http.post("/v1/public-tools/safe-zone/guide.png", json=body, timeout=60)
        if resp.is_error:
            self._check(resp)
        dest = Path(out_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(resp.content)
        return {
            "path": str(dest),
            "bytes": len(resp.content),
            "content_type": resp.headers.get("content-type", "image/png"),
        }

    def public_tool_convert_subtitles(
        self,
        payload: str,
        *,
        target_format: str,
        source_format: str = "auto",
    ) -> dict:
        """Convert SRT <-> WebVTT subtitles via POST /v1/public-tools/subtitles/convert."""
        return self._check(
            self.http.post(
                "/v1/public-tools/subtitles/convert",
                json={
                    "payload": payload,
                    "target_format": target_format,
                    "source_format": source_format,
                },
            )
        )

    def save_public_tool_artifact(
        self,
        *,
        tool_kind: str,
        title: str,
        payload: dict,
        artifact_id: str | None = None,
    ) -> dict:
        """Promote a public-tool output into this tenant's workspace via POST /v1/public-tools/artifacts."""
        body: dict = {"tool_kind": tool_kind, "title": title, "payload": payload}
        if artifact_id is not None:
            body["artifact_id"] = artifact_id
        return self._check(self.http.post("/v1/public-tools/artifacts", json=body))

    def list_public_tool_artifacts(self, *, tool_kind: str | None = None) -> list[dict]:
        """List this tenant's saved public-tool artifacts via GET /v1/public-tools/artifacts."""
        params = {"tool_kind": tool_kind} if tool_kind else None
        return self._check(self._get("/v1/public-tools/artifacts", params=params))

    def get_public_tool_artifact(self, artifact_id: str) -> dict:
        """Fetch one tenant-owned public-tool artifact via GET /v1/public-tools/artifacts/{id}."""
        return self._check(self._get(f"/v1/public-tools/artifacts/{quote(str(artifact_id), safe='')}"))

    def delete_public_tool_artifact(self, artifact_id: str) -> dict:
        """Delete one tenant-owned public-tool artifact via DELETE /v1/public-tools/artifacts/{id}."""
        return self._check(self.http.delete(f"/v1/public-tools/artifacts/{quote(str(artifact_id), safe='')}"))

    # ---------- Music videos with beat & lyric sync (VS-10-010) ----------

    def music_video_capabilities(self) -> dict:
        """Inspect librosa beat detection, ASR lyric sync, and licensed track availability."""
        return self._check(self._get("/v1/music-videos/capabilities"))

    def list_music_videos(self, *, limit: int = 50) -> list[dict]:
        """List this tenant's music video projects, newest first (GET /v1/music-videos)."""
        return self._check(self._get("/v1/music-videos", params={"limit": limit}))

    def create_music_video(
        self,
        title: str,
        *,
        audio_media_id: str | None = None,
        licensed_track_id: str | None = None,
        scene_media_ids: list[str] | None = None,
        fps: int = 30,
        width: int = 1080,
        height: int = 1920,
        cut_every_n_beats: int = 1,
        start_beat: int = 0,
        transition: str = "none",
        caption_style: str = "sweep",
        caption_font: str | None = None,
        caption_emoji: bool | None = None,
        visuals: str = "stock",
        lyrics_language: str | None = None,
        max_duration_s: float | None = None,
        sync_lyrics: bool = False,
    ) -> dict:
        """Create a beat-synced music video project (POST /v1/music-videos)."""
        body: dict[str, object] = {
            "title": title,
            "fps": fps,
            "width": width,
            "height": height,
            "cut_every_n_beats": cut_every_n_beats,
            "start_beat": start_beat,
            "transition": transition,
            "caption_style": caption_style,
            "visuals": visuals,
            "sync_lyrics": sync_lyrics,
        }
        if audio_media_id is not None:
            body["audio_media_id"] = str(audio_media_id)
        if licensed_track_id is not None:
            body["licensed_track_id"] = licensed_track_id
        if scene_media_ids is not None:
            body["scene_media_ids"] = [str(x) for x in scene_media_ids]
        if caption_font is not None:
            body["caption_font"] = str(caption_font)
        if caption_emoji is not None:
            body["caption_emoji"] = caption_emoji
        if lyrics_language is not None:
            body["lyrics_language"] = lyrics_language
        if max_duration_s is not None:
            body["max_duration_s"] = max_duration_s
        return self._check(self.http.post("/v1/music-videos", json=body, timeout=180))

    def get_music_video(self, music_video_id: str) -> dict:
        """Fetch one music video project by UUID (GET /v1/music-videos/{id})."""
        return self._check(self._get(f"/v1/music-videos/{quote(str(music_video_id), safe='')}"))

    def update_music_video(self, music_video_id: str, **fields: object) -> dict:
        """Update music video title, beat-cut cadence, caption style, or scene visuals."""
        body = {k: v for k, v in fields.items() if v is not None}
        return self._check(self.http.patch(f"/v1/music-videos/{quote(str(music_video_id), safe='')}", json=body))

    def delete_music_video(self, music_video_id: str) -> None:
        """Delete a music video project (DELETE /v1/music-videos/{id})."""
        r = self.http.delete(f"/v1/music-videos/{quote(str(music_video_id), safe='')}")
        if r.is_error:
            self._check(r)

    def analyze_music_video(
        self,
        music_video_id: str,
        *,
        fps: int | None = None,
        cut_every_n_beats: int | None = None,
        start_beat: int | None = None,
        sr: int = 22050,
        hop_length: int = 512,
    ) -> dict:
        """Re-run librosa beat detection and rebuild frame-aligned cuts (POST /v1/music-videos/{id}/analyze)."""
        body: dict[str, object] = {"sr": sr, "hop_length": hop_length}
        if fps is not None:
            body["fps"] = fps
        if cut_every_n_beats is not None:
            body["cut_every_n_beats"] = cut_every_n_beats
        if start_beat is not None:
            body["start_beat"] = start_beat
        return self._check(
            self.http.post(
                f"/v1/music-videos/{quote(str(music_video_id), safe='')}/analyze",
                json=body,
                timeout=180,
            )
        )

    def sync_music_video_lyrics(self, music_video_id: str, *, language: str | None = None) -> dict:
        """Run ASR word-level lyric transcription on a music video project (POST /v1/music-videos/{id}/sync-lyrics)."""
        body: dict[str, object] = {}
        if language is not None:
            body["language"] = language
        return self._check(
            self.http.post(
                f"/v1/music-videos/{quote(str(music_video_id), safe='')}/sync-lyrics",
                json=body,
                timeout=300,
            )
        )

    def music_video_beats(self, music_video_id: str) -> dict:
        """Fetch librosa beat analysis, beat cuts, and frame-alignment report (GET /v1/music-videos/{id}/beats)."""
        return self._check(self._get(f"/v1/music-videos/{quote(str(music_video_id), safe='')}/beats"))

    def music_video_lyrics(self, music_video_id: str, *, export_format: str = "json") -> dict | str:
        """Fetch ASR-timed lyrics as JSON, SRT, or VTT (GET /v1/music-videos/{id}/lyrics)."""
        resp = self._get(
            f"/v1/music-videos/{quote(str(music_video_id), safe='')}/lyrics",
            params={"format": export_format},
        )
        if resp.is_error:
            self._check(resp)
        if export_format == "json":
            return resp.json()
        return resp.text

    def render_music_video(
        self,
        music_video_id: str,
        *,
        fps: int | None = None,
        cut_every_n_beats: int | None = None,
        start_beat: int | None = None,
        transition: str | None = None,
        caption_style: str | None = None,
        caption_font: str | None = None,
        caption_emoji: bool | None = None,
        resync_lyrics: bool = False,
        idempotency_key: str | None = None,
    ) -> dict:
        """Queue a beat-synced, ASR-captioned music video render job (POST /v1/music-videos/{id}/render)."""
        body: dict[str, object] = {"resync_lyrics": resync_lyrics}
        if fps is not None:
            body["fps"] = fps
        if cut_every_n_beats is not None:
            body["cut_every_n_beats"] = cut_every_n_beats
        if start_beat is not None:
            body["start_beat"] = start_beat
        if transition is not None:
            body["transition"] = transition
        if caption_style is not None:
            body["caption_style"] = caption_style
        if caption_font is not None:
            body["caption_font"] = str(caption_font)
        if caption_emoji is not None:
            body["caption_emoji"] = caption_emoji
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        return self._check(
            self.http.post(
                f"/v1/music-videos/{quote(str(music_video_id), safe='')}/render",
                json=body,
                headers=headers,
            )
        )

    # ---------- Google Drive folder automation (VS-09-004) ----------

    def gdrive_authorize_url(
        self,
        *,
        client_id: str,
        redirect_uri: str,
        state: str,
        code_challenge: str,
        scopes: list[str] | None = None,
        access_type: str = "offline",
        prompt: str = "consent",
    ) -> dict:
        """Build a PKCE S256 Google OAuth authorize URL locked to drive.file."""
        body: dict = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "state": state,
            "code_challenge": code_challenge,
            "access_type": access_type,
            "prompt": prompt,
        }
        if scopes is not None:
            body["scopes"] = list(scopes)
        return self._check(self.http.post("/v1/gdrive/oauth/authorize-url", json=body))

    def gdrive_connections(self) -> list[dict]:
        """List this tenant's Google Drive OAuth connections (no tokens)."""
        return self._check(self.http.get("/v1/gdrive/connections"))

    def gdrive_connection(self, connection_id: str) -> dict:
        """Fetch one tenant-owned Google Drive OAuth connection."""
        return self._check(self.http.get(f"/v1/gdrive/connections/{quote(str(connection_id), safe='')}"))

    def create_gdrive_connection(
        self,
        *,
        access_token: str,
        granted_scopes: list[str] | None = None,
        refresh_token: str | None = None,
        account_email: str | None = None,
        connection_id: str | None = None,
        verify_remote_scopes: bool = False,
    ) -> dict:
        """Save a tenant-supplied Google Drive OAuth connection (drive.file scope only)."""
        body: dict = {
            "access_token": access_token,
            "verify_remote_scopes": verify_remote_scopes,
        }
        if granted_scopes is not None:
            body["granted_scopes"] = list(granted_scopes)
        if refresh_token is not None:
            body["refresh_token"] = refresh_token
        if account_email is not None:
            body["account_email"] = account_email
        if connection_id is not None:
            body["connection_id"] = connection_id
        return self._check(self.http.post("/v1/gdrive/connections", json=body))

    def update_gdrive_connection(
        self,
        connection_id: str,
        *,
        access_token: str,
        granted_scopes: list[str] | None = None,
        refresh_token: str | None = None,
        verify_remote_scopes: bool = False,
    ) -> dict:
        """Rotate OAuth tokens for a tenant-owned Google Drive connection."""
        body: dict = {
            "access_token": access_token,
            "verify_remote_scopes": verify_remote_scopes,
        }
        if granted_scopes is not None:
            body["granted_scopes"] = list(granted_scopes)
        if refresh_token is not None:
            body["refresh_token"] = refresh_token
        return self._check(self.http.patch(f"/v1/gdrive/connections/{quote(str(connection_id), safe='')}", json=body))

    def delete_gdrive_connection(self, connection_id: str) -> dict:
        """Delete a tenant-owned Google Drive connection and cascading watches."""
        return self._check(self.http.delete(f"/v1/gdrive/connections/{quote(str(connection_id), safe='')}"))

    def gdrive_watches(self) -> list[dict]:
        """List this tenant's watched Google Drive folder pairs."""
        return self._check(self.http.get("/v1/gdrive/watches"))

    def gdrive_watch(self, watch_id: str) -> dict:
        """Fetch one tenant-owned Google Drive folder watch."""
        return self._check(self.http.get(f"/v1/gdrive/watches/{quote(str(watch_id), safe='')}"))

    def create_gdrive_watch(
        self,
        *,
        connection_id: str,
        input_folder_id: str,
        output_folder_id: str,
        name: str = "Drive Watch",
        template: str = "bold",
        voice: str | None = None,
        clips_count: int = 3,
    ) -> dict:
        """Create a watched input/output Google Drive folder pair."""
        body: dict = {
            "connection_id": connection_id,
            "input_folder_id": input_folder_id,
            "output_folder_id": output_folder_id,
            "name": name,
            "template": template,
            "clips_count": clips_count,
        }
        if voice is not None:
            body["voice"] = voice
        return self._check(self.http.post("/v1/gdrive/watches", json=body))

    def update_gdrive_watch(
        self,
        watch_id: str,
        *,
        name: str | None = None,
        template: str | None = None,
        voice: str | None = None,
        clear_voice: bool = False,
        clips_count: int | None = None,
        paused: bool | None = None,
    ) -> dict:
        """Update settings or paused state on a watched Google Drive folder pair."""
        body: dict = {}
        if name is not None:
            body["name"] = name
        if template is not None:
            body["template"] = template
        if clear_voice:
            body["clear_voice"] = True
        elif voice is not None:
            body["voice"] = voice
        if clips_count is not None:
            body["clips_count"] = clips_count
        if paused is not None:
            body["paused"] = paused
        return self._check(self.http.patch(f"/v1/gdrive/watches/{quote(str(watch_id), safe='')}", json=body))

    def delete_gdrive_watch(self, watch_id: str) -> dict:
        """Delete a tenant-owned Google Drive folder watch."""
        return self._check(self.http.delete(f"/v1/gdrive/watches/{quote(str(watch_id), safe='')}"))

    def sync_gdrive_watch(
        self,
        watch_id: str,
        *,
        verify_remote_scopes: bool = False,
        rights_attested: bool = True,
        license_basis: str = "customer-owned",
        attested_by: str | None = None,
    ) -> dict:
        """Poll a watched Drive input folder, validate/catalog new videos, and queue jobs."""
        body: dict = {
            "verify_remote_scopes": verify_remote_scopes,
            "rights_attested": rights_attested,
            "license_basis": license_basis,
        }
        if attested_by is not None:
            body["attested_by"] = attested_by
        return self._check(
            self.http.post(
                f"/v1/gdrive/watches/{quote(str(watch_id), safe='')}/sync",
                json=body,
                timeout=300,
            )
        )

    def gdrive_items(self, *, watch_id: str | None = None) -> list[dict]:
        """List Google Drive sync items for this tenant, optionally filtered by watch_id."""
        params = {"watch_id": watch_id} if watch_id is not None else None
        return self._check(self.http.get("/v1/gdrive/items", params=params))

    def gdrive_item(self, item_id: str) -> dict:
        """Fetch one tenant-owned Google Drive sync item."""
        return self._check(self.http.get(f"/v1/gdrive/items/{quote(str(item_id), safe='')}"))

    def writeback_gdrive_item(
        self,
        item_id: str,
        *,
        approved: bool = True,
        include_captions: bool = True,
        include_manifest_json: bool = False,
        verify_remote_scopes: bool = False,
    ) -> dict:
        """Upload a succeeded job's rendered outputs back into the watched Drive output folder."""
        body = {
            "approved": approved,
            "include_captions": include_captions,
            "include_manifest_json": include_manifest_json,
            "verify_remote_scopes": verify_remote_scopes,
        }
        return self._check(
            self.http.post(
                f"/v1/gdrive/items/{quote(str(item_id), safe='')}/writeback",
                json=body,
                timeout=300,
            )
        )

    # ---------- consistent characters & photo-to-effect clips (VS-10-008) ----------

    def character_rigs(self) -> list[dict]:
        """List shipped commercial-safe VS-14 SVG character rigs."""
        return self._check(self._get("/v1/characters/rigs"))

    def characters(self) -> list[dict]:
        """List this tenant's active consistent characters."""
        return self._check(self._get("/v1/characters"))

    def character(self, character_id: str) -> dict:
        """Fetch one tenant-owned character."""
        return self._check(self._get(f"/v1/characters/{quote(str(character_id), safe='')}"))

    def create_character(
        self,
        name: str,
        *,
        kind: str = "rig",
        slug: str | None = None,
        description: str | None = None,
        appearance_notes: str | None = None,
        rig_id: str | None = None,
        doodle_sheet: dict | None = None,
        default_voice: str | None = None,
        depicts_real_person: bool | None = None,
        consent_attestation: dict | None = None,
        rights_basis: str | None = None,
    ) -> dict:
        """Create a tenant-owned character definition."""
        body: dict = {"name": name, "kind": kind}
        for key, value in (
            ("slug", slug),
            ("description", description),
            ("appearance_notes", appearance_notes),
            ("rig_id", rig_id),
            ("doodle_sheet", doodle_sheet),
            ("default_voice", default_voice),
            ("depicts_real_person", depicts_real_person),
            ("consent_attestation", consent_attestation),
            ("rights_basis", rights_basis),
        ):
            if value is not None:
                body[key] = value
        return self._check(self.http.post("/v1/characters", json=body))

    def update_character(
        self,
        character_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        appearance_notes: str | None = None,
        default_voice: str | None = None,
        consent_attestation: dict | None = None,
    ) -> dict:
        """Update metadata or consent attestation on a tenant-owned character."""
        body: dict = {}
        for key, value in (
            ("name", name),
            ("description", description),
            ("appearance_notes", appearance_notes),
            ("default_voice", default_voice),
            ("consent_attestation", consent_attestation),
        ):
            if value is not None:
                body[key] = value
        return self._check(self.http.patch(f"/v1/characters/{quote(str(character_id), safe='')}", json=body))

    def delete_character(self, character_id: str) -> dict:
        """Soft-delete a tenant-owned character and unlink its files."""
        return self._check(self.http.delete(f"/v1/characters/{quote(str(character_id), safe='')}"))

    def upload_character_reference(self, character_id: str, path: Path, *, label: str | None = None) -> dict:
        """Upload a verified PNG/JPEG/WebP reference photo for a character."""
        file_path = Path(path)
        params: dict[str, str] = {"filename": file_path.name}
        if label is not None:
            params["label"] = label
        return self._check(
            self.http.put(
                f"/v1/characters/{quote(str(character_id), safe='')}/references",
                params=params,
                content=file_path.read_bytes(),
                timeout=120,
            )
        )

    def upload_character_rig(self, character_id: str, svg_text: str, manifest: dict) -> dict:
        """Upload a custom VS-14 SVG rig + RigManifest for a character."""
        return self._check(
            self.http.put(
                f"/v1/characters/{quote(str(character_id), safe='')}/rig",
                json={"svg_text": svg_text, "manifest": manifest},
                timeout=120,
            )
        )

    def train_character(self, character_id: str, *, force: bool = False) -> dict:
        """Train/compile a character's identity pack once for cross-job reuse."""
        return self._check(
            self.http.post(
                f"/v1/characters/{quote(str(character_id), safe='')}/train",
                json={"force": force},
                timeout=300,
            )
        )

    def download_character_pose_sheet(self, character_id: str, dest: Path) -> Path:
        """Download a trained character's pose/reference sheet PNG to `dest`."""
        resp = self.http.get(
            f"/v1/characters/{quote(str(character_id), safe='')}/pose-sheet",
            timeout=120,
        )
        if resp.is_error:
            self._check(resp)
        out = Path(dest)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(resp.content)
        return out

    def create_character_job(
        self,
        character_id: str,
        topic: str,
        *,
        template: str = "bold",
        script: str | None = None,
        voice: str | None = None,
        speed: float | None = None,
        idempotency_key: str | None = None,
    ) -> dict:
        """Queue a video job via POST /v1/jobs reusing a trained consistent character."""
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else {}
        body: dict = {"topic": topic, "template": template, "character_id": str(character_id)}
        for key, value in (("script", script), ("voice", voice), ("speed", speed)):
            if value is not None:
                body[key] = value
        return self._check(self.http.post("/v1/jobs", json=body, headers=headers))

    def photo_effect_presets(self) -> list[dict]:
        """List supported photo-to-effect presets and their underlying canonical motion moves."""
        return self._check(self._get("/v1/photo-effects/presets"))

    def photo_effects(self) -> list[dict]:
        """List this tenant's rendered photo-to-effect clips."""
        return self._check(self._get("/v1/photo-effects"))

    def photo_effect(self, clip_id: str) -> dict:
        """Fetch one tenant-owned photo-to-effect clip."""
        return self._check(self._get(f"/v1/photo-effects/{quote(str(clip_id), safe='')}"))

    def create_photo_effect(
        self,
        *,
        character_id: str | None = None,
        source_media_id: str | None = None,
        image_base64: str | None = None,
        filename: str = "photo.png",
        effect: str = "ken_burns_zoom_in",
        duration_s: float = 4.0,
        aspect: str = "vertical",
        fps: int = 30,
        caption_text: str | None = None,
        depicts_real_person: bool | None = None,
        consent_attestation: dict | None = None,
        rights_basis: str | None = None,
    ) -> dict:
        """Render a photo-to-effect MP4 clip via POST /v1/photo-effects."""
        body: dict = {
            "effect": effect,
            "duration_s": duration_s,
            "aspect": aspect,
            "fps": fps,
            "filename": filename,
        }
        for key, value in (
            ("character_id", character_id),
            ("source_media_id", source_media_id),
            ("image_base64", image_base64),
            ("caption_text", caption_text),
            ("depicts_real_person", depicts_real_person),
            ("consent_attestation", consent_attestation),
            ("rights_basis", rights_basis),
        ):
            if value is not None:
                body[key] = value
        return self._check(self.http.post("/v1/photo-effects", json=body, timeout=300))

    def upload_photo_effect(
        self,
        path: Path,
        *,
        effect: str = "ken_burns_zoom_in",
        duration_s: float = 4.0,
        aspect: str = "vertical",
        fps: int = 30,
        caption_text: str | None = None,
        depicts_real_person: bool = True,
        consent_attestation: dict | None = None,
        rights_basis: str = "customer-owned",
    ) -> dict:
        """Render a photo-to-effect MP4 clip from a local image file via POST /v1/photo-effects/upload."""
        file_path = Path(path)
        form: dict[str, str] = {
            "effect": effect,
            "duration_s": str(duration_s),
            "aspect": aspect,
            "fps": str(fps),
            "depicts_real_person": "true" if depicts_real_person else "false",
            "rights_basis": rights_basis,
        }
        if caption_text is not None:
            form["caption_text"] = caption_text
        if consent_attestation is not None:
            if consent_attestation.get("who"):
                form["consent_who"] = str(consent_attestation["who"])
            if consent_attestation.get("when"):
                form["consent_when"] = str(consent_attestation["when"])
            if consent_attestation.get("scope"):
                form["consent_scope"] = str(consent_attestation["scope"])
            if consent_attestation.get("attested_by"):
                form["consent_attested_by"] = str(consent_attestation["attested_by"])
        return self._check(
            self.http.post(
                "/v1/photo-effects/upload",
                data=form,
                files={"file": (file_path.name, file_path.read_bytes(), "application/octet-stream")},
                timeout=300,
            )
        )

    def download_photo_effect_file(self, clip_id: str, filename: str, dest: Path) -> Path:
        """Download `output.mp4` or `verify.json` from a tenant-owned photo-to-effect clip."""
        resp = self.http.get(
            f"/v1/photo-effects/{quote(str(clip_id), safe='')}/files/{quote(filename, safe='')}",
            timeout=300,
        )
        if resp.is_error:
            self._check(resp)
        out = Path(dest)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(resp.content)
        return out

    def delete_photo_effect(self, clip_id: str) -> dict:
        """Soft-delete a tenant-owned photo-to-effect clip."""
        return self._check(self.http.delete(f"/v1/photo-effects/{quote(str(clip_id), safe='')}"))

    def longform_policy(self) -> dict:
        """Fetch this tenant plan's long-form 16:9 policy and quota limits (GET /v1/longform/policy)."""
        return self._check(self._get("/v1/longform/policy"))

    def longform_templates(self) -> list[dict]:
        """List built-in 16:9 and tenant custom long-form templates with plan caps (GET /v1/longform/templates)."""
        return self._check(self._get("/v1/longform/templates"))

    def longform_validate(self, payload: dict) -> dict:
        """Dry-run validate a long-form 16:9 job spec against template and plan limits (POST /v1/longform/validate)."""
        return self._check(self.http.post("/v1/longform/validate", json=payload))

    def longform_create_job(self, payload: dict, *, idempotency_key: str | None = None) -> dict:
        """Queue a 16:9 long-form video job (POST /v1/longform/jobs)."""
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        return self._check(self.http.post("/v1/longform/jobs", json=payload, headers=headers))

    def longform_list_jobs(self, *, limit: int = 20, status: str | None = None) -> list[dict]:
        """List this tenant's long-form 16:9 jobs (GET /v1/longform/jobs)."""
        params: dict[str, object] = {"limit": limit}
        if status is not None:
            params["status"] = status
        return self._check(self._get("/v1/longform/jobs", params=params))

    def longform_get_job(self, job_id: str) -> dict:
        """Fetch one tenant-owned long-form 16:9 job (GET /v1/longform/jobs/{job_id})."""
        return self._check(self._get(f"/v1/longform/jobs/{quote(str(job_id), safe='')}"))

    def longform_cancel_job(self, job_id: str) -> dict:
        """Cancel a queued or running long-form 16:9 job (POST /v1/longform/jobs/{job_id}/cancel)."""
        return self._check(self.http.post(f"/v1/longform/jobs/{quote(str(job_id), safe='')}/cancel"))

    def longform_job_verify(self, job_id: str) -> dict:
        """Fetch verify.json for a succeeded long-form 16:9 job (GET /v1/longform/jobs/{job_id}/verify)."""
        return self._check(self._get(f"/v1/longform/jobs/{quote(str(job_id), safe='')}/verify"))

    def longform_download_file(self, job_id: str, filename: str, dest: Path) -> Path:
        """Download a verified long-form artifact to `dest` (GET /v1/longform/jobs/{job_id}/files/{filename})."""
        r = self._get(f"/v1/longform/jobs/{quote(str(job_id), safe='')}/files/{quote(str(filename), safe='')}")
        if r.is_error:
            self._check(r)
        out = Path(dest)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(r.content)
        return out

    def intel_profile_create(
        self,
        *,
        upload_id: str | None = None,
        media_url: str | None = None,
        transcript: str | None = None,
        chapters: list | None = None,
        scene_threshold: float | None = None,
        idempotency_key: str | None = None,
    ) -> dict:
        """Queue a measured reference-profile job (POST /v1/intel/reference-profiles)."""
        body: dict[str, object] = {}
        if upload_id is not None:
            body["upload_id"] = upload_id
        if media_url is not None:
            body["media_url"] = media_url
        if transcript is not None:
            body["transcript"] = transcript
        if chapters is not None:
            body["chapters"] = chapters
        if scene_threshold is not None:
            body["scene_threshold"] = scene_threshold
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        return self._check(self.http.post("/v1/intel/reference-profiles", json=body, headers=headers))

    def intel_profiles_list(self, limit: int = 20) -> list[dict]:
        """List completed measured reference profiles for this tenant (GET /v1/intel/reference-profiles)."""
        return self._check(self._get("/v1/intel/reference-profiles", params={"limit": limit}))

    def intel_profile_get(self, profile_id: str) -> dict:
        """Inspect one measured reference profile (GET /v1/intel/reference-profiles/{profile_id})."""
        return self._check(self._get(f"/v1/intel/reference-profiles/{quote(str(profile_id), safe='')}"))

    def intel_profile_delete(self, profile_id: str) -> None:
        """Delete one measured reference profile (DELETE /v1/intel/reference-profiles/{profile_id})."""
        r = self.http.delete(f"/v1/intel/reference-profiles/{quote(str(profile_id), safe='')}")
        if r.is_error:
            self._check(r)

    def intel_format_profile_create(
        self,
        *,
        reference_profile_id: str | None = None,
        transcript: str | None = None,
        url_or_id: str | None = None,
    ) -> dict:
        """Extract a reusable FormatProfile (POST /v1/intel/format-profiles)."""
        body: dict[str, object] = {}
        if reference_profile_id is not None:
            body["reference_profile_id"] = reference_profile_id
        if transcript is not None:
            body["transcript"] = transcript
        if url_or_id is not None:
            body["url_or_id"] = url_or_id
        return self._check(self.http.post("/v1/intel/format-profiles", json=body, timeout=120))

    def intel_format_profiles_list(self, limit: int = 20) -> list[dict]:
        """List saved format profiles for this tenant (GET /v1/intel/format-profiles)."""
        return self._check(self._get("/v1/intel/format-profiles", params={"limit": limit}))

    def intel_format_profile_get(self, profile_id: str) -> dict:
        """Inspect one saved format profile (GET /v1/intel/format-profiles/{profile_id})."""
        return self._check(self._get(f"/v1/intel/format-profiles/{quote(str(profile_id), safe='')}"))

    def intel_topic_demand(
        self,
        topics: list[str] | tuple[str, ...],
        *,
        geo: str = "",
        timeframe: str = "today_3m",
    ) -> list[dict]:
        """Measure search demand and trend slope via paid intel provider (POST /v1/intel/topic-demand)."""
        body: dict[str, object] = {"topics": list(topics), "geo": geo, "timeframe": timeframe}
        return self._check(self.http.post("/v1/intel/topic-demand", json=body))

    def intel_niche_research(
        self,
        niche: str,
        *,
        seeds: list[str] | tuple[str, ...] | None = None,
        forbidden_topics: list[str] | tuple[str, ...] | None = None,
        language: str = "en",
    ) -> list[dict]:
        """Expand and rank niche topic candidates via paid intel provider (POST /v1/intel/niche)."""
        body: dict[str, object] = {
            "niche": niche,
            "seeds": list(seeds or ()),
            "forbidden_topics": list(forbidden_topics or ()),
            "language": language,
        }
        return self._check(self.http.post("/v1/intel/niche", json=body))

    # ---------- Talking AI avatar presenters (VS-10-004) ----------

    def list_stock_avatars(self) -> list[dict]:
        """List first-party commercially licensed stock avatars via GET /v1/avatars/stock."""
        return self._check(self._get("/v1/avatars/stock"))

    def get_stock_avatar(self, avatar_id: str) -> dict:
        """Fetch one stock avatar via GET /v1/avatars/stock/{avatar_id}."""
        return self._check(self._get(f"/v1/avatars/stock/{quote(str(avatar_id), safe='')}"))

    def list_avatar_providers(self) -> list[dict]:
        """List supported commercial lip-sync providers via GET /v1/avatars/providers."""
        return self._check(self._get("/v1/avatars/providers"))

    def configure_avatar_provider(
        self,
        provider: str,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        clear_api_key: bool = False,
        approved_for_live_calls: bool = False,
        cost_per_minute_usd: float | None = None,
    ) -> dict:
        """Save tenant credentials and live-call approval for an external lip-sync provider."""
        body: dict[str, object] = {
            "clear_api_key": clear_api_key,
            "approved_for_live_calls": approved_for_live_calls,
        }
        if base_url is not None:
            body["base_url"] = base_url
        if api_key is not None:
            body["api_key"] = api_key
        if cost_per_minute_usd is not None:
            body["cost_per_minute_usd"] = cost_per_minute_usd
        return self._check(self.http.put(f"/v1/avatars/providers/{quote(str(provider), safe='')}", json=body))

    def delete_avatar_provider(self, provider: str) -> dict:
        """Disconnect an external lip-sync provider via DELETE /v1/avatars/providers/{provider}."""
        r = self.http.delete(f"/v1/avatars/providers/{quote(str(provider), safe='')}")
        if r.status_code == 204:
            return {"deleted": True, "provider": str(provider)}
        return self._check(r)

    def create_custom_avatar(
        self,
        *,
        name: str,
        image_base64: str,
        license_attestation: str,
        consent_attestation: dict,
        description: str = "",
        voice_id: str | None = None,
        voice_consent_attestation: str | None = None,
        style_preset: str = "studio_neutral",
    ) -> dict:
        """Register a tenant-private custom avatar via POST /v1/avatars/custom."""
        body: dict[str, object] = {
            "name": name,
            "description": description,
            "image_base64": image_base64,
            "license_attestation": license_attestation,
            "consent_attestation": dict(consent_attestation),
            "style_preset": style_preset,
        }
        if voice_id is not None:
            body["voice_id"] = voice_id
        if voice_consent_attestation is not None:
            body["voice_consent_attestation"] = voice_consent_attestation
        return self._check(self.http.post("/v1/avatars/custom", json=body))

    def list_custom_avatars(self, *, limit: int = 50) -> list[dict]:
        """List this tenant's custom avatars via GET /v1/avatars/custom."""
        return self._check(self._get("/v1/avatars/custom", params={"limit": limit}))

    def get_custom_avatar(self, avatar_id: str) -> dict:
        """Fetch one custom avatar via GET /v1/avatars/custom/{avatar_id}."""
        return self._check(self._get(f"/v1/avatars/custom/{quote(str(avatar_id), safe='')}"))

    def delete_custom_avatar(self, avatar_id: str) -> dict:
        """Delete one custom avatar via DELETE /v1/avatars/custom/{avatar_id}."""
        r = self.http.delete(f"/v1/avatars/custom/{quote(str(avatar_id), safe='')}")
        if r.status_code == 204:
            return {"deleted": True, "avatar_id": str(avatar_id)}
        return self._check(r)

    def create_avatar_scene(
        self,
        *,
        avatar_id: str,
        title: str,
        script: str,
        voice: str | None = None,
        voice_consent_attestation: str | None = None,
        speed: float = 1.0,
        lipsync_provider: str = "native_lipsync",
        width: int = 1080,
        height: int = 1920,
        fps: int = 30,
        background_color: str = "#111827",
        caption_style: str = "clean",
        watermark_text: str = "AI-GENERATED PRESENTER",
    ) -> dict:
        """Create a talking AI avatar presenter scene via POST /v1/avatars/scenes."""
        body: dict[str, object] = {
            "avatar_id": avatar_id,
            "title": title,
            "script": script,
            "speed": speed,
            "lipsync_provider": lipsync_provider,
            "width": width,
            "height": height,
            "fps": fps,
            "background_color": background_color,
            "caption_style": caption_style,
            "watermark_text": watermark_text,
        }
        if voice is not None:
            body["voice"] = voice
        if voice_consent_attestation is not None:
            body["voice_consent_attestation"] = voice_consent_attestation
        return self._check(self.http.post("/v1/avatars/scenes", json=body))

    def list_avatar_scenes(
        self,
        *,
        avatar_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict]:
        """List this tenant's avatar scenes via GET /v1/avatars/scenes."""
        params: dict[str, object] = {"limit": limit}
        if avatar_id is not None:
            params["avatar_id"] = avatar_id
        if status is not None:
            params["status"] = status
        return self._check(self._get("/v1/avatars/scenes", params=params))

    def get_avatar_scene(self, scene_id: str) -> dict:
        """Fetch one avatar scene via GET /v1/avatars/scenes/{scene_id}."""
        return self._check(self._get(f"/v1/avatars/scenes/{quote(str(scene_id), safe='')}"))

    def update_avatar_scene(self, scene_id: str, **changes: object) -> dict:
        """Update an avatar scene via PATCH /v1/avatars/scenes/{scene_id}."""
        body = {k: v for k, v in changes.items() if v is not None}
        return self._check(self.http.patch(f"/v1/avatars/scenes/{quote(str(scene_id), safe='')}", json=body))

    def delete_avatar_scene(self, scene_id: str) -> dict:
        """Delete an avatar scene via DELETE /v1/avatars/scenes/{scene_id}."""
        r = self.http.delete(f"/v1/avatars/scenes/{quote(str(scene_id), safe='')}")
        if r.status_code == 204:
            return {"deleted": True, "scene_id": str(scene_id)}
        return self._check(r)

    def render_avatar_scene(
        self,
        scene_id: str,
        *,
        approve_external_provider: bool = False,
        async_job: bool = False,
    ) -> dict:
        """Render an avatar scene via POST /v1/avatars/scenes/{scene_id}/render."""
        body = {
            "approve_external_provider": approve_external_provider,
            "async_job": async_job,
        }
        return self._check(self.http.post(f"/v1/avatars/scenes/{quote(str(scene_id), safe='')}/render", json=body))

    def get_avatar_scene_disclosure(self, scene_id: str) -> dict:
        """Inspect AI-generated disclosure & provenance metadata via GET /v1/avatars/scenes/{scene_id}/disclosure."""
        return self._check(self._get(f"/v1/avatars/scenes/{quote(str(scene_id), safe='')}/disclosure"))

    def download_avatar_scene_artifact(self, scene_id: str, filename: str, dest: Path) -> Path:
        """Download a rendered avatar artifact via GET /v1/avatars/scenes/{scene_id}/artifacts/{filename}."""
        path = f"/v1/avatars/scenes/{quote(str(scene_id), safe='')}/artifacts/{quote(str(filename), safe='')}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        with self.http.stream("GET", path) as r:
            if r.is_error:
                r.read()
                self._check(r)
            with dest.open("wb") as fh:
                for chunk in r.iter_bytes():
                    fh.write(chunk)
        return dest

    # --- Voice Studio: cloning, design, and voice changer (VS-10-006) ---

    def voice_studio_models(self, *, capability: str | None = None) -> dict:
        """List commercial-licensed voice models via GET /v1/voice-studio/models."""
        params: dict[str, object] = {}
        if capability:
            params["capability"] = capability
        return self._check(self.http.get("/v1/voice-studio/models", params=params or None))

    def voice_consent_phrase(self, *, speaker_name: str | None = None) -> dict:
        """Fetch the account-holder consent phrase challenge via GET /v1/voice-studio/consent-phrase."""
        params: dict[str, object] = {}
        if speaker_name:
            params["speaker_name"] = speaker_name
        return self._check(self.http.get("/v1/voice-studio/consent-phrase", params=params or None))

    def list_custom_voices(self, *, kind: str | None = None) -> list[dict]:
        """List this tenant's private custom voices via GET /v1/voice-studio/voices."""
        params: dict[str, object] = {}
        if kind:
            params["kind"] = kind
        return self._check(self.http.get("/v1/voice-studio/voices", params=params or None))

    def get_custom_voice(self, voice_id: str) -> dict:
        """Inspect one tenant-private custom voice via GET /v1/voice-studio/voices/{voice_id}."""
        return self._check(self.http.get(f"/v1/voice-studio/voices/{quote(str(voice_id), safe='')}"))

    def clone_voice(
        self,
        *,
        name: str,
        sample_upload_id: str,
        consent_attestation: dict,
        description: str = "",
        language: str = "en-us",
        model_id: str | None = None,
        voicebox_profile_id: str | None = None,
    ) -> dict:
        """Clone the account holder's voice with a recorded consent phrase via POST /v1/voice-studio/voices/clone."""
        body: dict[str, object] = {
            "name": name,
            "sample_upload_id": str(sample_upload_id),
            "consent_attestation": dict(consent_attestation),
            "description": description,
            "language": language,
        }
        if model_id is not None:
            body["model_id"] = model_id
        if voicebox_profile_id is not None:
            body["voicebox_profile_id"] = voicebox_profile_id
        return self._check(self.http.post("/v1/voice-studio/voices/clone", json=body))

    def design_voice(
        self,
        *,
        name: str,
        description: str,
        language: str | None = None,
        model_id: str | None = None,
        gender: str | None = None,
        age_group: str | None = None,
        accent: str | None = None,
        tone: str | None = None,
        pitch_semitones: float | None = None,
        pace: float | None = None,
        warmth: float | None = None,
    ) -> dict:
        """Design a reusable commercial synthetic voice via POST /v1/voice-studio/voices/design."""
        body: dict[str, object] = {"name": name, "description": description}
        for key, val in (
            ("language", language),
            ("model_id", model_id),
            ("gender", gender),
            ("age_group", age_group),
            ("accent", accent),
            ("tone", tone),
            ("pitch_semitones", pitch_semitones),
            ("pace", pace),
            ("warmth", warmth),
        ):
            if val is not None:
                body[key] = val
        return self._check(self.http.post("/v1/voice-studio/voices/design", json=body))

    def update_custom_voice(
        self,
        voice_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        pitch_semitones: float | None = None,
        pace: float | None = None,
        warmth: float | None = None,
    ) -> dict:
        """Update a tenant-private custom voice via PATCH /v1/voice-studio/voices/{voice_id}."""
        body: dict[str, object] = {}
        for key, val in (
            ("name", name),
            ("description", description),
            ("pitch_semitones", pitch_semitones),
            ("pace", pace),
            ("warmth", warmth),
        ):
            if val is not None:
                body[key] = val
        return self._check(self.http.patch(f"/v1/voice-studio/voices/{quote(str(voice_id), safe='')}", json=body))

    def delete_custom_voice(self, voice_id: str) -> dict:
        """Permanently delete a tenant-private custom voice via DELETE /v1/voice-studio/voices/{voice_id}."""
        r = self.http.delete(f"/v1/voice-studio/voices/{quote(str(voice_id), safe='')}")
        if r.status_code == 204:
            return {"deleted": True, "voice_id": str(voice_id)}
        return self._check(r)

    def download_custom_voice_preview(self, voice_id: str, dest: Path) -> Path:
        """Download a tenant-private custom voice's watermarked WAV preview."""
        r = self.http.get(f"/v1/voice-studio/voices/{quote(str(voice_id), safe='')}/preview")
        if r.status_code >= 400:
            self._check(r)
        out = Path(dest)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(r.content)
        return out

    def synthesize_custom_voice(
        self,
        voice_id: str,
        *,
        text: str,
        speed: float | None = None,
    ) -> dict:
        """Synthesize speech with a custom voice via POST /v1/voice-studio/voices/{voice_id}/synthesize."""
        body: dict[str, object] = {"text": text}
        if speed is not None:
            body["speed"] = speed
        return self._check(
            self.http.post(f"/v1/voice-studio/voices/{quote(str(voice_id), safe='')}/synthesize", json=body)
        )

    def change_voice(
        self,
        *,
        source_upload_id: str,
        target_voice_id: str,
        consent_attestation: dict,
        model_id: str | None = None,
        pitch_shift_semitones: float | None = None,
    ) -> dict:
        """Convert the voice on an uploaded audio/video file via POST /v1/voice-studio/change."""
        body: dict[str, object] = {
            "source_upload_id": str(source_upload_id),
            "target_voice_id": target_voice_id,
            "consent_attestation": dict(consent_attestation),
        }
        if model_id is not None:
            body["model_id"] = model_id
        if pitch_shift_semitones is not None:
            body["pitch_shift_semitones"] = pitch_shift_semitones
        return self._check(self.http.post("/v1/voice-studio/change", json=body))

    def list_voice_changes(self, *, limit: int = 50) -> list[dict]:
        """List this tenant's voice-changer conversion runs via GET /v1/voice-studio/changes."""
        return self._check(self.http.get("/v1/voice-studio/changes", params={"limit": limit}))

    def get_voice_change(self, run_id: str) -> dict:
        """Inspect one voice-changer conversion run via GET /v1/voice-studio/changes/{run_id}."""
        return self._check(self.http.get(f"/v1/voice-studio/changes/{quote(str(run_id), safe='')}"))

    def download_voice_change_output(self, run_id: str, dest: Path) -> Path:
        """Download a voice-changer output artifact via GET /v1/voice-studio/changes/{run_id}/output."""
        r = self.http.get(f"/v1/voice-studio/changes/{quote(str(run_id), safe='')}/output")
        if r.status_code >= 400:
            self._check(r)
        out = Path(dest)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(r.content)
        return out

    def delete_voice_change(self, run_id: str) -> dict:
        """Delete a voice-changer conversion run via DELETE /v1/voice-studio/changes/{run_id}."""
        r = self.http.delete(f"/v1/voice-studio/changes/{quote(str(run_id), safe='')}")
        if r.status_code == 204:
            return {"deleted": True, "run_id": str(run_id)}
        return self._check(r)

    # ---------- Custom avatar of yourself (VS-10-005) ----------

    def self_avatar_consent_template(self) -> dict:
        """Return canonical consent template & recording policy (GET /v1/self-avatars/consent-template)."""
        return self._check(self._get("/v1/self-avatars/consent-template"))

    def create_self_avatar(
        self,
        *,
        name: str,
        consent_attestation: dict,
        description: str = "",
        source_video_upload_id: str | None = None,
        source_video_base64: str | None = None,
        source_video_filename: str | None = None,
        consent_recording_upload_id: str | None = None,
        consent_recording_base64: str | None = None,
        consent_recording_filename: str | None = None,
        default_voice: str = "af_bella",
        voice_consent_attestation: str | None = None,
        style_preset: str = "studio_clean",
        watermark_text: str = "AI-GENERATED SELF-AVATAR",
    ) -> dict:
        """Enroll a custom self-avatar from recorded video + recorded consent statement (POST /v1/self-avatars)."""
        body: dict[str, object] = {
            "name": name,
            "description": description,
            "consent_attestation": consent_attestation,
            "default_voice": default_voice,
            "style_preset": style_preset,
            "watermark_text": watermark_text,
        }
        if source_video_upload_id is not None:
            body["source_video_upload_id"] = str(source_video_upload_id)
        if source_video_base64 is not None:
            body["source_video_base64"] = source_video_base64
        if source_video_filename is not None:
            body["source_video_filename"] = source_video_filename
        if consent_recording_upload_id is not None:
            body["consent_recording_upload_id"] = str(consent_recording_upload_id)
        if consent_recording_base64 is not None:
            body["consent_recording_base64"] = consent_recording_base64
        if consent_recording_filename is not None:
            body["consent_recording_filename"] = consent_recording_filename
        if voice_consent_attestation is not None:
            body["voice_consent_attestation"] = voice_consent_attestation
        return self._check(self.http.post("/v1/self-avatars", json=body, timeout=180))

    def list_self_avatars(self, *, limit: int = 50) -> list[dict]:
        """List this tenant's custom self-avatars (GET /v1/self-avatars)."""
        return self._check(self._get("/v1/self-avatars", params={"limit": limit}))

    def get_self_avatar(self, avatar_id: str) -> dict:
        """Inspect one custom self-avatar (GET /v1/self-avatars/{avatar_id})."""
        return self._check(self._get(f"/v1/self-avatars/{quote(str(avatar_id), safe='')}"))

    def update_self_avatar(
        self,
        avatar_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        default_voice: str | None = None,
        voice_consent_attestation: str | None = None,
        style_preset: str | None = None,
        watermark_text: str | None = None,
    ) -> dict:
        """Update mutable defaults on a custom self-avatar (PATCH /v1/self-avatars/{avatar_id})."""
        body: dict[str, object] = {}
        if name is not None:
            body["name"] = name
        if description is not None:
            body["description"] = description
        if default_voice is not None:
            body["default_voice"] = default_voice
        if voice_consent_attestation is not None:
            body["voice_consent_attestation"] = voice_consent_attestation
        if style_preset is not None:
            body["style_preset"] = style_preset
        if watermark_text is not None:
            body["watermark_text"] = watermark_text
        return self._check(self.http.patch(f"/v1/self-avatars/{quote(str(avatar_id), safe='')}", json=body))

    def delete_self_avatar(self, avatar_id: str) -> dict:
        """Permanently delete a custom self-avatar, recordings, and renders (DELETE /v1/self-avatars/{id})."""
        return self._check(self.http.delete(f"/v1/self-avatars/{quote(str(avatar_id), safe='')}"))

    def get_self_avatar_consent(self, avatar_id: str) -> dict:
        """Inspect recorded consent attestation and hashes (GET /v1/self-avatars/{avatar_id}/consent)."""
        return self._check(self._get(f"/v1/self-avatars/{quote(str(avatar_id), safe='')}/consent"))

    def download_self_avatar_media(self, avatar_id: str, kind: str, dest: Path) -> Path:
        """Download portrait.png, source_video, or consent_recording (GET /v1/self-avatars/{avatar_id}/media/{kind})."""
        target = Path(dest)
        target.parent.mkdir(parents=True, exist_ok=True)
        path = f"/v1/self-avatars/{quote(str(avatar_id), safe='')}/media/{quote(str(kind), safe='')}"
        with self.http.stream("GET", path, timeout=300) as r:
            if r.is_error:
                r.read()
                self._check(r)
            with target.open("wb") as fh:
                for chunk in r.iter_bytes():
                    fh.write(chunk)
        return target

    def render_self_avatar(
        self,
        avatar_id: str,
        *,
        title: str,
        script: str,
        voice: str | None = None,
        voice_consent_attestation: str | None = None,
        speed: float = 1.0,
        lipsync_provider: str = "native_self_lipsync",
        width: int = 1080,
        height: int = 1920,
        fps: int = 30,
        background_color: str = "#111827",
        caption_style: str = "clean",
        watermark_text: str | None = None,
    ) -> dict:
        """Render a talking-head MP4 from a self-avatar (POST /v1/self-avatars/{avatar_id}/renders)."""
        body: dict[str, object] = {
            "title": title,
            "script": script,
            "speed": speed,
            "lipsync_provider": lipsync_provider,
            "width": width,
            "height": height,
            "fps": fps,
            "background_color": background_color,
            "caption_style": caption_style,
        }
        if voice is not None:
            body["voice"] = voice
        if voice_consent_attestation is not None:
            body["voice_consent_attestation"] = voice_consent_attestation
        if watermark_text is not None:
            body["watermark_text"] = watermark_text
        return self._check(
            self.http.post(f"/v1/self-avatars/{quote(str(avatar_id), safe='')}/renders", json=body, timeout=300)
        )

    def list_self_avatar_renders(self, avatar_id: str, *, limit: int = 50) -> list[dict]:
        """List renders for one self-avatar (GET /v1/self-avatars/{avatar_id}/renders)."""
        return self._check(
            self._get(f"/v1/self-avatars/{quote(str(avatar_id), safe='')}/renders", params={"limit": limit})
        )

    def get_self_avatar_render(self, avatar_id: str, render_id: str) -> dict:
        """Inspect one self-avatar render (GET /v1/self-avatars/{avatar_id}/renders/{render_id})."""
        return self._check(
            self._get(f"/v1/self-avatars/{quote(str(avatar_id), safe='')}/renders/{quote(str(render_id), safe='')}")
        )

    def get_self_avatar_render_provenance(self, avatar_id: str, render_id: str) -> dict:
        """Inspect AI disclosure & provenance (GET /v1/self-avatars/{avatar_id}/renders/{render_id}/provenance)."""
        return self._check(
            self._get(
                f"/v1/self-avatars/{quote(str(avatar_id), safe='')}/renders/{quote(str(render_id), safe='')}/provenance"
            )
        )

    def download_self_avatar_artifact(self, avatar_id: str, render_id: str, filename: str, dest: Path) -> Path:
        """Download output.mp4, preview.png, metadata.json, provenance.json, or captions.srt."""
        target = Path(dest)
        target.parent.mkdir(parents=True, exist_ok=True)
        path = (
            f"/v1/self-avatars/{quote(str(avatar_id), safe='')}/renders/"
            f"{quote(str(render_id), safe='')}/artifacts/{quote(str(filename), safe='')}"
        )
        with self.http.stream("GET", path, timeout=300) as r:
            if r.is_error:
                r.read()
                self._check(r)
            with target.open("wb") as fh:
                for chunk in r.iter_bytes():
                    fh.write(chunk)
        return target

    def delete_self_avatar_render(self, avatar_id: str, render_id: str) -> dict:
        """Delete one self-avatar render and its artifacts (DELETE /v1/self-avatars/{avatar_id}/renders/{render_id})."""
        return self._check(
            self.http.delete(
                f"/v1/self-avatars/{quote(str(avatar_id), safe='')}/renders/{quote(str(render_id), safe='')}"
            )
        )

    # ---------- AI music generation (/v1/music/*, VS-10-007) ----------

    def music_models(self) -> dict:
        """List verified commercial-use AI music models, license terms, and tenant quota status."""
        return self._check(self.http.get("/v1/music/models"))

    def estimate_music(
        self,
        prompt: str,
        *,
        model_id: str = "procedural-music-v1",
        duration_s: int = 15,
        mood: str = "upbeat",
        genre: str = "electronic",
        bpm: int | None = None,
        instrumental: bool = True,
    ) -> dict:
        """Dry-run validation and cost/quota estimate for AI music generation."""
        body: dict = {
            "prompt": prompt,
            "model_id": model_id,
            "duration_s": duration_s,
            "mood": mood,
            "genre": genre,
            "instrumental": instrumental,
        }
        if bpm is not None:
            body["bpm"] = bpm
        return self._check(self.http.post("/v1/music/estimate", json=body))

    def generate_music_track(
        self,
        prompt: str,
        *,
        title: str | None = None,
        model_id: str = "procedural-music-v1",
        duration_s: int = 15,
        mood: str = "upbeat",
        genre: str = "electronic",
        bpm: int | None = None,
        seed: int | None = None,
        instrumental: bool = True,
        approve_paid: bool = False,
        save_to_library: bool = True,
        idempotency_key: str | None = None,
    ) -> dict:
        """Generate a commercial-licensed original instrumental AI music track."""
        body: dict = {
            "prompt": prompt,
            "model_id": model_id,
            "duration_s": duration_s,
            "mood": mood,
            "genre": genre,
            "instrumental": instrumental,
            "approve_paid": approve_paid,
            "save_to_library": save_to_library,
        }
        if title is not None:
            body["title"] = title
        if bpm is not None:
            body["bpm"] = bpm
        if seed is not None:
            body["seed"] = seed
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        return self._check(self.http.post("/v1/music/tracks", json=body, headers=headers, timeout=300))

    def music_tracks(
        self,
        *,
        model_id: str | None = None,
        mood: str | None = None,
        genre: str | None = None,
        q: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict]:
        """List generated AI music tracks belonging to the authenticated tenant."""
        params: dict = {"limit": limit, "offset": offset}
        if model_id is not None:
            params["model_id"] = model_id
        if mood is not None:
            params["mood"] = mood
        if genre is not None:
            params["genre"] = genre
        if q is not None:
            params["q"] = q
        return self._check(self.http.get("/v1/music/tracks", params=params))

    def music_track(self, track_id: str) -> dict:
        """Inspect one owned AI music track (metadata, commercial license, provenance)."""
        return self._check(self.http.get(f"/v1/music/tracks/{quote(str(track_id), safe='')}"))

    def download_music_track(self, track_id: str, dest: Path) -> Path:
        """Download the verified WAV audio bytes for an owned AI music track to `dest`."""
        dest_path = Path(dest)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        with self.http.stream("GET", f"/v1/music/tracks/{quote(str(track_id), safe='')}/audio", timeout=120) as resp:
            if resp.status_code >= 400:
                resp.read()
                self._check(resp)
            with dest_path.open("wb") as fh:
                for chunk in resp.iter_bytes():
                    fh.write(chunk)
        return dest_path

    def save_music_track_to_library(self, track_id: str) -> dict:
        """Register an owned AI music track in the Tenant Media Library for job reuse."""
        return self._check(self.http.post(f"/v1/music/tracks/{quote(str(track_id), safe='')}/save-to-library"))

    def render_music_track(
        self,
        track_id: str,
        topic: str,
        *,
        template: str | None = None,
        script: str | None = None,
        voice: str | None = None,
        visuals: str | None = None,
        music_gain_db: float | None = -18.0,
        music_duck: bool = True,
        idempotency_key: str | None = None,
    ) -> dict:
        """Queue a 9:16 video render job using this AI music track as its ducked background bed."""
        body: dict = {"topic": topic, "music_duck": music_duck}
        if template is not None:
            body["template"] = template
        if script is not None:
            body["script"] = script
        if voice is not None:
            body["voice"] = voice
        if visuals is not None:
            body["visuals"] = visuals
        if music_gain_db is not None:
            body["music_gain_db"] = music_gain_db
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        return self._check(
            self.http.post(f"/v1/music/tracks/{quote(str(track_id), safe='')}/render", json=body, headers=headers)
        )

    def delete_music_track(self, track_id: str) -> dict:
        """Delete an owned AI music track and its stored audio bytes."""
        return self._check(self.http.delete(f"/v1/music/tracks/{quote(str(track_id), safe='')}"))

    # ---------- owner-attested YouTube & social link imports (VS-09-007) ----------

    def link_import_platforms(self) -> dict:
        """List supported link-import platforms, policy rules, and plan limits (GET /v1/link-imports/platforms)."""
        return self._check(self._get("/v1/link-imports/platforms"))

    def link_import_inspect(self, url: str) -> dict:
        """Validate a video link against HTTPS, SSRF, and platform policy (POST /v1/link-imports/inspect)."""
        return self._check(self.http.post("/v1/link-imports/inspect", json={"url": url}))

    def link_import_create(
        self,
        url: str,
        *,
        rights_attested: bool,
        rights_statement: str,
        attested_by: str,
        license_basis: str = "owner",
        attested_at: str | None = None,
        attribution: str | None = None,
        filename: str | None = None,
        create_project: bool = False,
        name: str | None = None,
        folder: str = "/",
        idempotency_key: str | None = None,
    ) -> dict:
        """Queue a rights-attested YouTube or social video link import (POST /v1/link-imports)."""
        body: dict[str, object] = {
            "url": url,
            "rights_attested": rights_attested,
            "rights_statement": rights_statement,
            "attested_by": attested_by,
            "license_basis": license_basis,
            "create_project": create_project,
            "folder": folder,
        }
        if attested_at is not None:
            body["attested_at"] = attested_at
        if attribution is not None:
            body["attribution"] = attribution
        if filename is not None:
            body["filename"] = filename
        if name is not None:
            body["name"] = name
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        return self._check(self.http.post("/v1/link-imports", json=body, headers=headers))

    def link_imports(
        self,
        *,
        status: str | None = None,
        platform: str | None = None,
        limit: int = 50,
    ) -> list[dict]:
        """List this tenant's link imports (GET /v1/link-imports)."""
        params: dict[str, object] = {"limit": limit}
        if status is not None:
            params["status"] = status
        if platform is not None:
            params["platform"] = platform
        return self._check(self._get("/v1/link-imports", params=params))

    def link_import(self, import_id: str) -> dict:
        """Inspect one tenant-owned link import (GET /v1/link-imports/{import_id})."""
        return self._check(self._get(f"/v1/link-imports/{quote(str(import_id), safe='')}"))

    def link_import_provenance(self, import_id: str) -> dict:
        """Inspect rights attestation and provenance for a link import (GET /v1/link-imports/{id}/provenance)."""
        return self._check(self._get(f"/v1/link-imports/{quote(str(import_id), safe='')}/provenance"))

    def link_import_caption(
        self,
        import_id: str,
        *,
        captions: dict | None = None,
        webhook_url: str | None = None,
        webhook_events: list[str] | None = None,
        idempotency_key: str | None = None,
    ) -> dict:
        """Queue a 9:16 captioned render job from a succeeded link import (POST /v1/link-imports/{id}/caption)."""
        body: dict[str, object] = {}
        if captions is not None:
            body["captions"] = captions
        if webhook_url is not None:
            body["webhook_url"] = webhook_url
        if webhook_events is not None:
            body["webhook_events"] = webhook_events
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        return self._check(
            self.http.post(
                f"/v1/link-imports/{quote(str(import_id), safe='')}/caption",
                json=body,
                headers=headers,
            )
        )

    def link_import_delete(self, import_id: str) -> None:
        """Soft-delete a tenant-owned link import (DELETE /v1/link-imports/{import_id})."""
        r = self.http.delete(f"/v1/link-imports/{quote(str(import_id), safe='')}")
        if r.is_error:
            self._check(r)

    # ---------- Storyboard / Production Timeline ----------

    def storyboard_schema(self) -> dict:
        """Fetch the published Draft 2020-12 JSON Schema for Storyboard v1 (GET /v1/schemas/storyboard/1)."""
        return self._check(self._get("/v1/schemas/storyboard/1"))

    def storyboard_validate_payload(self, spec: dict) -> dict:
        """Validate an arbitrary storyboard payload with JSON-pointer errors (POST /v1/storyboards/validate)."""
        return self._check(self.http.post("/v1/storyboards/validate", json=spec))

    def storyboard_create(self, spec: dict) -> dict:
        """Create a stored storyboard (POST /v1/storyboards)."""
        return self._check(self.http.post("/v1/storyboards", json=spec))

    def storyboard_draft(
        self,
        *,
        title: str,
        brief: str | None = None,
        script: str | None = None,
        canvas: tuple[int, int] | list[int] | None = None,
        fps: int = 30,
        target_duration_ms: int | None = None,
        speaker: str = "Narrator",
        caption_style: str = "bounce",
        music_bpm: float = 116.0,
        duck_to_pct: float = 25.0,
    ) -> dict:
        """Draft a storyboard from a brief or script (POST /v1/storyboards/draft)."""
        body: dict[str, object] = {
            "title": title,
            "fps": fps,
            "speaker": speaker,
            "caption_style": caption_style,
            "music_bpm": music_bpm,
            "duck_to_pct": duck_to_pct,
        }
        if brief is not None:
            body["brief"] = brief
        if script is not None:
            body["script"] = script
        if canvas is not None:
            body["canvas"] = list(canvas)
        if target_duration_ms is not None:
            body["target_duration_ms"] = target_duration_ms
        return self._check(self.http.post("/v1/storyboards/draft", json=body))

    def storyboard_import(
        self,
        content: str,
        *,
        fmt: str = "md",
        title: str | None = None,
        canvas: tuple[int, int] | list[int] | None = None,
        fps: int = 30,
        dry_run: bool = False,
    ) -> dict:
        """Import a 7-column Markdown or CSV production table into a storyboard (POST /v1/storyboards/import)."""
        body: dict[str, object] = {
            "format": fmt,
            "content": content,
            "fps": fps,
            "dry_run": dry_run,
        }
        if title is not None:
            body["title"] = title
        if canvas is not None:
            body["canvas"] = list(canvas)
        return self._check(self.http.post("/v1/storyboards/import", json=body))

    def storyboard_list(self, *, limit: int = 50) -> list[dict]:
        """List this tenant's storyboards (GET /v1/storyboards)."""
        return self._check(self._get("/v1/storyboards", params={"limit": limit}))

    def storyboard_get(self, storyboard_id: str) -> dict:
        """Fetch one storyboard by ID (GET /v1/storyboards/{storyboard_id})."""
        return self._check(self._get(f"/v1/storyboards/{quote(str(storyboard_id), safe='')}"))

    def storyboard_update(self, storyboard_id: str, patch: dict) -> dict:
        """Update an owned storyboard (PATCH /v1/storyboards/{storyboard_id})."""
        return self._check(self.http.patch(f"/v1/storyboards/{quote(str(storyboard_id), safe='')}", json=patch))

    def storyboard_delete(self, storyboard_id: str) -> None:
        """Delete an owned storyboard (DELETE /v1/storyboards/{storyboard_id})."""
        r = self.http.delete(f"/v1/storyboards/{quote(str(storyboard_id), safe='')}")
        if r.is_error:
            self._check(r)

    def storyboard_validate(self, storyboard_id: str) -> dict:
        """Validate a stored storyboard (POST /v1/storyboards/{storyboard_id}/validate)."""
        return self._check(self.http.post(f"/v1/storyboards/{quote(str(storyboard_id), safe='')}/validate"))

    def storyboard_approve(
        self,
        storyboard_id: str,
        *,
        notes: str = "",
        content_hash: str | None = None,
        approver: str | None = None,
    ) -> dict:
        """Approve a storyboard revision (POST /v1/storyboards/{storyboard_id}/approve)."""
        body: dict[str, object] = {"notes": notes}
        if content_hash is not None:
            body["content_hash"] = content_hash
        if approver is not None:
            body["approver"] = approver
        return self._check(self.http.post(f"/v1/storyboards/{quote(str(storyboard_id), safe='')}/approve", json=body))

    def storyboard_compile(
        self,
        storyboard_id: str,
        *,
        seed: int = 0,
        narration_mode: str = "espeak",
    ) -> dict:
        """Compile an approved storyboard into RenderSpec v1 (POST /v1/storyboards/{storyboard_id}/compile)."""
        body = {"seed": seed, "narration_mode": narration_mode}
        return self._check(self.http.post(f"/v1/storyboards/{quote(str(storyboard_id), safe='')}/compile", json=body))

    def storyboard_render(
        self,
        storyboard_id: str,
        *,
        seed: int = 0,
        narration_mode: str = "espeak",
        idempotency_key: str | None = None,
    ) -> dict:
        """Compile an approved storyboard and queue a RenderSpec v1 job (POST /v1/storyboards/{id}/render)."""
        body = {"seed": seed, "narration_mode": narration_mode}
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else {}
        return self._check(
            self.http.post(
                f"/v1/storyboards/{quote(str(storyboard_id), safe='')}/render",
                json=body,
                headers=headers,
            )
        )

    def storyboard_export(self, storyboard_id: str, *, fmt: str = "md") -> str:
        """Export a storyboard as Markdown, CSV, or JSON text (GET /v1/storyboards/{storyboard_id}/export)."""
        r = self._get(f"/v1/storyboards/{quote(str(storyboard_id), safe='')}/export", params={"format": fmt})
        if r.is_error:
            self._check(r)
        return r.text

    # ---------- Clip Sourcing & Fair-Use Guardrails ----------

    def clip_sources_search(
        self,
        query: str,
        *,
        sources: list[str] | None = None,
        web_urls: list[str] | None = None,
        cc_only: bool = False,
        limit: int = 15,
        include_blocked: bool = False,
    ) -> dict:
        """Search official APIs and web sources for ranked clip candidates (POST /v1/clips/sources/search)."""
        body: dict[str, object] = {
            "query": query,
            "cc_only": cc_only,
            "limit": limit,
            "include_blocked": include_blocked,
        }
        if sources is not None:
            body["sources"] = list(sources)
        if web_urls:
            body["web_urls"] = list(web_urls)
        return self._check(self.http.post("/v1/clips/sources/search", json=body))

    def clip_sources_fetch(
        self,
        source_url: str,
        *,
        segment_in_ms: int = 0,
        segment_out_ms: int = 8000,
        platform: str | None = None,
        channel_owner: str | None = None,
        title: str | None = None,
        license_detected: str | None = None,
        source_duration_ms: int | None = None,
        is_music_only: bool = False,
        has_real_person: bool = False,
    ) -> dict:
        """Fetch a bounded clip segment under SSRF/DRM/fair-use guardrails (POST /v1/clips/sources/fetch)."""
        body: dict[str, object] = {
            "source_url": source_url,
            "segment_in_ms": segment_in_ms,
            "segment_out_ms": segment_out_ms,
            "is_music_only": is_music_only,
            "has_real_person": has_real_person,
        }
        if platform is not None:
            body["platform"] = platform
        if channel_owner is not None:
            body["channel_owner"] = channel_owner
        if title is not None:
            body["title"] = title
        if license_detected is not None:
            body["license_detected"] = license_detected
        if source_duration_ms is not None:
            body["source_duration_ms"] = source_duration_ms
        return self._check(self.http.post("/v1/clips/sources/fetch", json=body))

    def clip_sources_list(
        self,
        *,
        use_mode: str | None = None,
        platform: str | None = None,
        include_taken_down: bool = False,
        limit: int = 50,
    ) -> dict:
        """List tenant sourced internet clips with provenance (GET /v1/clips/sources)."""
        params: dict[str, object] = {"limit": limit, "include_taken_down": include_taken_down}
        if use_mode:
            params["use_mode"] = use_mode
        if platform:
            params["platform"] = platform
        return self._check(self._get("/v1/clips/sources", params=params))

    def clip_source_get(self, clip_id: str) -> dict:
        """Inspect one sourced clip with provenance (GET /v1/clips/sources/{clip_id})."""
        return self._check(self._get(f"/v1/clips/sources/{quote(str(clip_id), safe='')}"))

    def clip_sources_takedown(
        self,
        *,
        reason: str,
        clip_id: str | None = None,
        source_url: str | None = None,
        domain: str | None = None,
        channel_owner: str | None = None,
        claimant: str | None = None,
        block_future: bool = True,
    ) -> dict:
        """Record a takedown, block source, and flag affected jobs/publications (POST /v1/clips/sources/takedown)."""
        body: dict[str, object] = {"reason": reason, "block_future": block_future}
        if clip_id is not None:
            body["clip_id"] = clip_id
        if source_url is not None:
            body["source_url"] = source_url
        if domain is not None:
            body["domain"] = domain
        if channel_owner is not None:
            body["channel_owner"] = channel_owner
        if claimant is not None:
            body["claimant"] = claimant
        return self._check(self.http.post("/v1/clips/sources/takedown", json=body))

    def clip_takedowns_list(self, *, limit: int = 50) -> dict:
        """List tenant takedown records (GET /v1/clips/takedowns)."""
        return self._check(self._get("/v1/clips/takedowns", params={"limit": limit}))

    def clip_blocked_sources_list(self) -> dict:
        """List tenant blocked clip sources (GET /v1/clips/blocked-sources)."""
        return self._check(self._get("/v1/clips/blocked-sources"))

    def clip_blocked_sources_add(self, *, match_kind: str, value: str, reason: str = "") -> dict:
        """Add a blocked clip source rule (POST /v1/clips/blocked-sources)."""
        return self._check(
            self.http.post(
                "/v1/clips/blocked-sources",
                json={"match_kind": match_kind, "value": value, "reason": reason},
            )
        )

    def clip_blocked_sources_delete(self, block_id: str) -> dict:
        """Remove a blocked clip source rule (DELETE /v1/clips/blocked-sources/{block_id})."""
        return self._check(self.http.delete(f"/v1/clips/blocked-sources/{quote(str(block_id), safe='')}"))

    def clip_policy_get(self) -> dict:
        """Read tenant clip-sourcing fair-use guardrail policy (GET /v1/clips/policy)."""
        return self._check(self._get("/v1/clips/policy"))

    def clip_policy_update(self, patch: dict[str, object]) -> dict:
        """Update tenant clip-sourcing guardrail policy with audit log (PUT /v1/clips/policy)."""
        return self._check(self.http.put("/v1/clips/policy", json=patch))

    def clip_policy_audit(self, *, limit: int = 50) -> dict:
        """Read tenant clip-sourcing policy audit trail (GET /v1/clips/policy/audit)."""
        return self._check(self._get("/v1/clips/policy/audit", params={"limit": limit}))

    def clip_validate(
        self,
        *,
        storyboard: dict | None = None,
        render_spec: dict | None = None,
    ) -> dict:
        """Validate a storyboard or RenderSpec against clip-sourcing guardrails (POST /v1/clips/validate)."""
        body: dict[str, object] = {}
        if storyboard is not None:
            body["storyboard"] = storyboard
        if render_spec is not None:
            body["render_spec"] = render_spec
        return self._check(self.http.post("/v1/clips/validate", json=body))

    def clip_plan_create(
        self,
        *,
        topic: str,
        brief: str,
        clip_ids: list[str] | None = None,
        search_sources: list[str] | None = None,
        research_source_ids: list[str] | None = None,
        target_duration_ms: int = 30_000,
    ) -> dict:
        """Build a clip-sourced storyboard draft awaiting human approval (POST /v1/clips/plans)."""
        body: dict[str, object] = {
            "topic": topic,
            "brief": brief,
            "target_duration_ms": target_duration_ms,
        }
        if clip_ids:
            body["clip_ids"] = list(clip_ids)
        if search_sources is not None:
            body["search_sources"] = list(search_sources)
        if research_source_ids:
            body["research_source_ids"] = list(research_source_ids)
        return self._check(self.http.post("/v1/clips/plans", json=body))

    def clip_plan_realtime(
        self,
        *,
        trend_report_id: str | None = None,
        breaking_topic: str | None = None,
        suggestion_index: int = 0,
        clip_ids: list[str] | None = None,
        search_sources: list[str] | None = None,
    ) -> dict:
        """Trigger a real-time trend clip-sourcing storyboard draft (POST /v1/clips/plans/realtime)."""
        body: dict[str, object] = {"suggestion_index": suggestion_index}
        if trend_report_id is not None:
            body["trend_report_id"] = trend_report_id
        if breaking_topic is not None:
            body["breaking_topic"] = breaking_topic
        if clip_ids:
            body["clip_ids"] = list(clip_ids)
        if search_sources is not None:
            body["search_sources"] = list(search_sources)
        return self._check(self.http.post("/v1/clips/plans/realtime", json=body))

    def clip_plans_list(self, *, limit: int = 50) -> dict:
        """List clip-sourcing storyboard plans (GET /v1/clips/plans)."""
        return self._check(self._get("/v1/clips/plans", params={"limit": limit}))

    def clip_plan_get(self, plan_id: str) -> dict:
        """Inspect one clip-sourcing storyboard plan (GET /v1/clips/plans/{plan_id})."""
        return self._check(self._get(f"/v1/clips/plans/{quote(str(plan_id), safe='')}"))

    def clip_plan_approve(
        self,
        plan_id: str,
        *,
        content_hash: str,
        notes: str = "",
        queue_render: bool = False,
    ) -> dict:
        """Approve a storyboard draft at the human gate (POST /v1/clips/plans/{plan_id}/approve)."""
        return self._check(
            self.http.post(
                f"/v1/clips/plans/{quote(str(plan_id), safe='')}/approve",
                json={"content_hash": content_hash, "notes": notes, "queue_render": queue_render},
            )
        )

    def clip_plan_reject(self, plan_id: str, *, notes: str = "") -> dict:
        """Reject a storyboard draft at the human gate (POST /v1/clips/plans/{plan_id}/reject)."""
        return self._check(
            self.http.post(
                f"/v1/clips/plans/{quote(str(plan_id), safe='')}/reject",
                json={"notes": notes},
            )
        )

    # ---------- Style from URL (VS-15-014) ----------

    def create_template_from_url(
        self,
        url: str,
        *,
        name: str | None = None,
        render_sample: bool = True,
        idempotency_key: str | None = None,
    ) -> dict:
        """Queue a staged Style-from-URL job (POST /v1/templates/from-url)."""
        body: dict[str, object] = {"url": url, "render_sample": render_sample}
        if name is not None:
            body["name"] = name
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        return self._check(self.http.post("/v1/templates/from-url", json=body, headers=headers))

    def list_templates_from_url(self, limit: int = 20) -> list[dict]:
        """List Style-from-URL jobs for this tenant (GET /v1/templates/from-url)."""
        return self._check(self._get("/v1/templates/from-url", params={"limit": limit}))

    def get_template_from_url(self, style_job_id: str, *, wait_s: int = 0) -> dict:
        """Inspect a Style-from-URL job status, stages, and draft template (GET /v1/templates/from-url/{id})."""
        params = {"wait_s": wait_s} if wait_s > 0 else None
        timeout = max(35.0, float(wait_s) + 10.0) if wait_s > 0 else None
        kwargs = {"params": params}
        if timeout is not None:
            kwargs["timeout"] = timeout
        return self._check(self._get(f"/v1/templates/from-url/{quote(str(style_job_id), safe='')}", **kwargs))

    def template_from_url_events(self, style_job_id: str) -> dict:
        """Fetch stage progress events for a Style-from-URL job (GET /v1/templates/from-url/{id}/events)."""
        return self._check(self._get(f"/v1/templates/from-url/{quote(str(style_job_id), safe='')}/events"))

    def template_from_url_report(self, style_job_id: str) -> dict:
        """Fetch measured profile, citations, storyboard, and report (GET /v1/templates/from-url/{id}/report)."""
        return self._check(self._get(f"/v1/templates/from-url/{quote(str(style_job_id), safe='')}/report"))

    def update_template_from_url(self, style_job_id: str, payload: dict[str, object]) -> dict:
        """Edit or rename fields on a Style-from-URL template draft (PATCH /v1/templates/from-url/{id})."""
        return self._check(self.http.patch(f"/v1/templates/from-url/{quote(str(style_job_id), safe='')}", json=payload))

    def save_template_from_url(
        self,
        style_job_id: str,
        *,
        template_id: str | None = None,
        name: str | None = None,
        description: str | None = None,
        overwrite: bool = False,
    ) -> dict:
        """Save a Style-from-URL draft as a tenant VS-08-008 custom template (POST /v1/templates/from-url/{id}/save)."""
        body: dict[str, object] = {"overwrite": overwrite}
        if template_id is not None:
            body["id"] = template_id
        if name is not None:
            body["name"] = name
        if description is not None:
            body["description"] = description
        return self._check(
            self.http.post(f"/v1/templates/from-url/{quote(str(style_job_id), safe='')}/save", json=body)
        )

    def rerun_template_from_url(
        self,
        style_job_id: str,
        *,
        from_stage: str = "fetch",
        render_sample: bool = True,
    ) -> dict:
        """Re-run a Style-from-URL job from a resumable stage (POST /v1/templates/from-url/{id}/rerun)."""
        return self._check(
            self.http.post(
                f"/v1/templates/from-url/{quote(str(style_job_id), safe='')}/rerun",
                json={"from_stage": from_stage, "render_sample": render_sample},
            )
        )

    def delete_template_from_url(self, style_job_id: str) -> dict:
        """Delete a Style-from-URL job and its cached scratch artifacts (DELETE /v1/templates/from-url/{id})."""
        return self._check(self.http.delete(f"/v1/templates/from-url/{quote(str(style_job_id), safe='')}"))

    def download_template_from_url_preview(self, style_job_id: str, dest: Path, *, sample: bool = False) -> Path:
        """Download the PNG preview frame or 10-15s sample MP4 for a Style-from-URL draft."""
        suffix = "sample.mp4" if sample else "preview.png"
        path = f"/v1/templates/from-url/{quote(str(style_job_id), safe='')}/{suffix}"
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with self.http.stream("GET", path) as r:
            if r.is_error:
                r.read()
                self._check(r)
            with dest.open("wb") as fh:
                for chunk in r.iter_bytes():
                    fh.write(chunk)
        return dest

    # ---------- Channel Studio (faceless channel factory) ----------

    def channel_studio_research_niches(self, niches: list[str], *, use_live_youtube: bool = False) -> dict:
        """Wizard step 1: evaluate candidate faceless channel niches."""
        return self._check(
            self.http.post(
                "/v1/channel-studio/wizard/research-niches",
                json={"niches": niches, "use_live_youtube": use_live_youtube},
            )
        )

    def channel_studio_style_frame(
        self,
        *,
        niche: str,
        look_prompt: str,
        style_id: str | None = None,
        palette: list[str] | None = None,
        aspect: str = "vertical",
    ) -> dict:
        """Wizard step 2: generate a channel style frame and derive its StyleBible."""
        body: dict = {"niche": niche, "look_prompt": look_prompt, "aspect": aspect}
        if style_id is not None:
            body["style_id"] = style_id
        if palette is not None:
            body["palette"] = palette
        return self._check(self.http.post("/v1/channel-studio/wizard/style-frame", json=body))

    def channel_studio_voice_samples(
        self,
        *,
        niche: str,
        sample_text: str | None = None,
        styles: list[str] | None = None,
        voice_ids: list[str] | None = None,
    ) -> dict:
        """Wizard step 3: generate 2 narrator voice samples for auditioning."""
        body: dict = {"niche": niche}
        if sample_text is not None:
            body["sample_text"] = sample_text
        if styles is not None:
            body["styles"] = styles
        if voice_ids is not None:
            body["voice_ids"] = voice_ids
        return self._check(self.http.post("/v1/channel-studio/wizard/voice-samples", json=body))

    def channel_studio_channels(self) -> list[dict]:
        """List this tenant's Channel Studio brains."""
        return self._check(self.http.get("/v1/channel-studio/channels"))

    def channel_studio_channel(self, channel_id: str) -> dict:
        """Get one Channel Studio brain."""
        return self._check(self.http.get(f"/v1/channel-studio/channels/{quote(str(channel_id), safe='')}"))

    def create_channel_studio(self, body: dict) -> dict:
        """Create a tenant-scoped Channel Studio brain."""
        return self._check(self.http.post("/v1/channel-studio/channels", json=body))

    def update_channel_studio(self, channel_id: str, body: dict) -> dict:
        """Update a tenant-scoped Channel Studio brain."""
        return self._check(self.http.patch(f"/v1/channel-studio/channels/{quote(str(channel_id), safe='')}", json=body))

    def delete_channel_studio(self, channel_id: str) -> dict:
        """Delete a tenant-scoped Channel Studio brain."""
        return self._check(self.http.delete(f"/v1/channel-studio/channels/{quote(str(channel_id), safe='')}"))

    def generate_channel_studio_art(self, channel_id: str, *, cast_labels: list[str] | None = None) -> dict:
        """Generate profile picture (800x800) and banner (2560x1440) in the channel style."""
        body: dict = {}
        if cast_labels is not None:
            body["cast_labels"] = cast_labels
        return self._check(
            self.http.post(f"/v1/channel-studio/channels/{quote(str(channel_id), safe='')}/art", json=body)
        )

    def create_channel_studio_episode(self, channel_id: str, body: dict) -> dict:
        """Produce one episode through a Channel Studio brain (with style-drift QA & self-review)."""
        return self._check(
            self.http.post(
                f"/v1/channel-studio/channels/{quote(str(channel_id), safe='')}/episodes",
                json=body,
                timeout=300,
            )
        )

    def channel_studio_episodes(self, *, channel_id: str | None = None) -> list[dict]:
        """List Channel Studio episodes for this tenant."""
        params = {"channel_id": str(channel_id)} if channel_id else {}
        return self._check(self.http.get("/v1/channel-studio/episodes", params=params))

    def channel_studio_episode(self, episode_id: str) -> dict:
        """Inspect one Channel Studio episode."""
        return self._check(self.http.get(f"/v1/channel-studio/episodes/{quote(str(episode_id), safe='')}"))

    def approve_channel_studio_episode(self, episode_id: str, *, notes: str = "") -> dict:
        """Approve a Channel Studio episode for publishing."""
        return self._check(
            self.http.post(
                f"/v1/channel-studio/episodes/{quote(str(episode_id), safe='')}/approve",
                json={"notes": notes},
            )
        )

    def reject_channel_studio_episode(self, episode_id: str, *, notes: str = "") -> dict:
        """Reject a Channel Studio episode."""
        return self._check(
            self.http.post(
                f"/v1/channel-studio/episodes/{quote(str(episode_id), safe='')}/reject",
                json={"notes": notes},
            )
        )

    def download_channel_studio_episode_file(self, episode_id: str, filename: str, dest: Path) -> Path:
        """Download an artifact from a Channel Studio episode."""
        resp = self.http.get(
            f"/v1/channel-studio/episodes/{quote(str(episode_id), safe='')}/files/{quote(filename, safe='')}",
            timeout=300,
        )
        if resp.is_error:
            self._check(resp)
        out = Path(dest)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(resp.content)
        return out

    def create_channel_studio_batch(self, channel_id: str, body: dict) -> dict:
        """Produce N episodes in one request inheriting the channel brain."""
        return self._check(
            self.http.post(
                f"/v1/channel-studio/channels/{quote(str(channel_id), safe='')}/batches",
                json=body,
                timeout=300,
            )
        )

    def channel_studio_batches(self, *, channel_id: str | None = None) -> list[dict]:
        """List Channel Studio batches."""
        params = {"channel_id": str(channel_id)} if channel_id else {}
        return self._check(self.http.get("/v1/channel-studio/batches", params=params))

    def channel_studio_batch(self, batch_id: str) -> dict:
        """Inspect one Channel Studio batch."""
        return self._check(self.http.get(f"/v1/channel-studio/batches/{quote(str(batch_id), safe='')}"))

    def generate_channel_studio_packaging(self, episode_id: str, *, concepts: list[str] | None = None) -> dict:
        """Generate 3 thumbnail concepts + titles + phone-size legibility check for an episode."""
        body: dict = {}
        if concepts is not None:
            body["concepts"] = concepts
        return self._check(
            self.http.post(
                f"/v1/channel-studio/episodes/{quote(str(episode_id), safe='')}/packaging",
                json=body,
            )
        )

    def edit_channel_studio_thumbnail_region(
        self,
        episode_id: str,
        *,
        thumbnail_index: int = 0,
        instruction: str,
        region: str | dict[str, float] = "subject",
        operation: str = "brighten",
        strength: float = 1.45,
    ) -> dict:
        """Apply a region-targeted edit ('brighten only X') to one episode thumbnail."""
        return self._check(
            self.http.post(
                f"/v1/channel-studio/episodes/{quote(str(episode_id), safe='')}/packaging/edit-region",
                json={
                    "thumbnail_index": thumbnail_index,
                    "instruction": instruction,
                    "region": region,
                    "operation": operation,
                    "strength": strength,
                },
            )
        )

    def check_channel_studio_thumbnail_legibility(
        self,
        image_b64: str,
        *,
        text_overlay: str = "",
        text_height_ratio: float | None = None,
        min_score: float = 60.0,
    ) -> dict:
        """Score phone-size legibility (168x94 and 320x180) of a thumbnail image."""
        body: dict = {
            "image_b64": image_b64,
            "text_overlay": text_overlay,
            "min_score": min_score,
        }
        if text_height_ratio is not None:
            body["text_height_ratio"] = text_height_ratio
        return self._check(self.http.post("/v1/channel-studio/thumbnails/legibility", json=body))

    # ---------- Colab GPU compute backend (owner/internal use only) ----------

    def colab_status(self) -> dict:
        """Check owner-only Colab GPU compute backend status."""
        return self._check(self.http.get("/v1/colab/status"))

    def colab_models(self) -> dict:
        """List verified commercially-licensed open models allowed on Colab GPU."""
        return self._check(self.http.get("/v1/colab/models"))

    def colab_usage(self) -> dict:
        """Get Colab GPU compute unit and approximate USD usage summary."""
        return self._check(self.http.get("/v1/colab/usage"))

    def colab_jobs(self) -> list[dict]:
        """List Colab GPU compute jobs for this tenant."""
        return self._check(self.http.get("/v1/colab/jobs"))

    def colab_job(self, job_id: str) -> dict:
        """Inspect one Colab GPU compute job."""
        return self._check(self.http.get(f"/v1/colab/jobs/{quote(str(job_id), safe='')}"))

    def colab_comfyui_image(self, body: dict) -> dict:
        """Submit a verified-license ComfyUI image job on owner Colab GPU."""
        return self._check(self.http.post("/v1/colab/jobs/comfyui-image", json=body, timeout=300))

    def colab_comfyui_video(self, body: dict) -> dict:
        """Submit a verified-license ComfyUI video job on owner Colab GPU."""
        return self._check(self.http.post("/v1/colab/jobs/comfyui-video", json=body, timeout=300))

    def colab_blender_render(self, body: dict) -> dict:
        """Submit a headless Blender Cycles OptiX 3D render job on owner Colab GPU."""
        return self._check(self.http.post("/v1/colab/jobs/blender-render", json=body, timeout=300))

    def colab_disconnect_session(self, session_id: str) -> dict:
        """Disconnect and delete a Colab GPU runtime session (session hygiene)."""
        return self._check(self.http.post(f"/v1/colab/sessions/{quote(str(session_id), safe='')}/disconnect"))

    # ---------- Researched script mode (VS-15-004) ----------

    def generate_researched_script(
        self,
        topic: str,
        *,
        domain: str = "general",
        outline: dict | None = None,
        format_profile: dict | None = None,
        study_chapters: list[int] | None = None,
        source_ids: list[str] | None = None,
        inline_sources: list[dict] | None = None,
        fact_sheet: dict | None = None,
        rubric_threshold: float = 7.0,
        min_coverage: float | None = None,
        run_rubric_judge: bool = True,
        strict: bool = False,
    ) -> dict:
        """Generate and verify a cited researched script (POST /v1/researched-scripts/generate)."""
        body: dict[str, object] = {
            "topic": topic,
            "domain": domain,
            "rubric_threshold": rubric_threshold,
            "run_rubric_judge": run_rubric_judge,
            "strict": strict,
        }
        if outline is not None:
            body["outline"] = outline
        if format_profile is not None:
            body["format_profile"] = format_profile
        if study_chapters is not None:
            body["study_chapters"] = list(study_chapters)
        if source_ids:
            body["source_ids"] = list(source_ids)
        if inline_sources:
            body["inline_sources"] = list(inline_sources)
        if fact_sheet is not None:
            body["fact_sheet"] = fact_sheet
        if min_coverage is not None:
            body["min_coverage"] = min_coverage
        return self._check(self.http.post("/v1/researched-scripts/generate", json=body, timeout=180))

    def evaluate_researched_script_rubric(
        self,
        *,
        run_id: str | None = None,
        topic: str | None = None,
        script: dict | None = None,
        outline: dict | None = None,
        format_profile: dict | None = None,
        study_chapters: list[int] | None = None,
        fact_sheet: dict | None = None,
        threshold: float = 7.0,
        use_judge: bool = False,
        strict: bool = False,
    ) -> dict:
        """Evaluate a researched script against a reference outline rubric (POST /v1/researched-scripts/rubric)."""
        body: dict[str, object] = {"threshold": threshold, "use_judge": use_judge, "strict": strict}
        if run_id is not None:
            body["run_id"] = str(run_id)
        if topic is not None:
            body["topic"] = topic
        if script is not None:
            body["script"] = script
        if outline is not None:
            body["outline"] = outline
        if format_profile is not None:
            body["format_profile"] = format_profile
        if study_chapters is not None:
            body["study_chapters"] = list(study_chapters)
        if fact_sheet is not None:
            body["fact_sheet"] = fact_sheet
        return self._check(self.http.post("/v1/researched-scripts/rubric", json=body, timeout=120))

    def list_researched_scripts(
        self,
        *,
        status: str | None = None,
        domain: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict]:
        """List stored researched script runs for this tenant (GET /v1/researched-scripts)."""
        params: dict[str, object] = {"limit": limit, "offset": offset}
        if status is not None:
            params["status"] = status
        if domain is not None:
            params["domain"] = domain
        return self._check(self._get("/v1/researched-scripts", params=params))

    def get_researched_script(self, run_id: str) -> dict:
        """Inspect one researched script run with citations and rubric (GET /v1/researched-scripts/{run_id})."""
        return self._check(self._get(f"/v1/researched-scripts/{quote(str(run_id), safe='')}"))

    def delete_researched_script(self, run_id: str) -> dict:
        """Delete a researched script run (DELETE /v1/researched-scripts/{run_id})."""
        r = self.http.delete(f"/v1/researched-scripts/{quote(str(run_id), safe='')}")
        if r.is_error:
            self._check(r)
        return {"deleted": True, "id": str(run_id)}

    def render_researched_script(
        self,
        run_id: str,
        *,
        template: str = "bold",
        voice: str | None = None,
        speed: float | None = None,
        visuals: str | None = None,
        caption_style: str | None = None,
        channel_id: str | None = None,
        preset_id: str | None = None,
        brand_kit_id: str | None = None,
    ) -> dict:
        """Queue a render job from a verified researched script run (POST /v1/researched-scripts/{run_id}/render)."""
        body: dict[str, object] = {"template": template}
        if voice is not None:
            body["voice"] = voice
        if speed is not None:
            body["speed"] = speed
        if visuals is not None:
            body["visuals"] = visuals
        if caption_style is not None:
            body["caption_style"] = caption_style
        if channel_id is not None:
            body["channel_id"] = str(channel_id)
        if preset_id is not None:
            body["preset_id"] = str(preset_id)
        if brand_kit_id is not None:
            body["brand_kit_id"] = str(brand_kit_id)
        return self._check(self.http.post(f"/v1/researched-scripts/{quote(str(run_id), safe='')}/render", json=body))

    # ---------- Job-linked YouTube Analytics v2 ingestion (VS-12-007) ----------

    def youtube_analytics(
        self,
        *,
        video_format: str | None = None,
        job_id: str | None = None,
        publication_id: str | None = None,
        channel_profile_id: str | None = None,
        period_start: str | None = None,
        period_end: str | None = None,
        limit: int = 100,
    ) -> dict:
        """List stored YouTube Analytics records tied to production jobs (GET /v1/analytics/youtube)."""
        params: dict[str, object] = {"limit": limit}
        if video_format:
            params["video_format"] = video_format
        if job_id:
            params["job_id"] = job_id
        if publication_id:
            params["publication_id"] = publication_id
        if channel_profile_id:
            params["channel_profile_id"] = channel_profile_id
        if period_start:
            params["period_start"] = period_start
        if period_end:
            params["period_end"] = period_end
        return self._check(self._get("/v1/analytics/youtube", params=params))

    def youtube_analytics_summary(
        self,
        *,
        channel_profile_id: str | None = None,
        period_start: str | None = None,
        period_end: str | None = None,
    ) -> dict:
        """Return separated Shorts vs long-form YouTube Analytics rollups (GET /v1/analytics/youtube/summary)."""
        params: dict[str, object] = {}
        if channel_profile_id:
            params["channel_profile_id"] = channel_profile_id
        if period_start:
            params["period_start"] = period_start
        if period_end:
            params["period_end"] = period_end
        return self._check(self._get("/v1/analytics/youtube/summary", params=params or None))

    def youtube_job_analytics(self, job_id: str) -> dict:
        """Return YouTube Analytics snapshots tied to one production job (GET /v1/analytics/youtube/jobs/{job_id})."""
        return self._check(self._get(f"/v1/analytics/youtube/jobs/{quote(str(job_id), safe='')}"))

    def youtube_analytics_record(self, record_id: str) -> dict:
        """Return one stored YouTube Analytics record with retention curve (GET /v1/analytics/youtube/records/{id})."""
        return self._check(self._get(f"/v1/analytics/youtube/records/{quote(str(record_id), safe='')}"))

    def youtube_analytics_definitions(self) -> dict:
        """Return canonical YouTube Analytics metric definitions (GET /v1/analytics/youtube/definitions)."""
        return self._check(self._get("/v1/analytics/youtube/definitions"))

    def ingest_youtube_analytics(self, body: dict) -> dict:
        """Trigger idempotent YouTube Analytics v2 ingestion (POST /v1/analytics/youtube/ingest)."""
        return self._check(self.http.post("/v1/analytics/youtube/ingest", json=body, timeout=120))

    # ---------- Retention at timeline events (VS-15-011) ----------

    def retention_timeline_definitions(self) -> dict:
        """Return retention-at-timeline-events metric definitions (GET /v1/analytics/retention/definitions)."""
        return self._check(self._get("/v1/analytics/retention/definitions"))

    def list_retention_format_specs(self) -> dict:
        """List this tenant's per-format retention window specs (GET /v1/analytics/retention/format-specs)."""
        return self._check(self._get("/v1/analytics/retention/format-specs"))

    def get_retention_format_spec(self, format_key: str) -> dict:
        """Inspect one per-format retention spec (GET /v1/analytics/retention/format-specs/{format_key})."""
        return self._check(self._get(f"/v1/analytics/retention/format-specs/{quote(str(format_key), safe='')}"))

    def upsert_retention_format_spec(self, format_key: str, body: dict) -> dict:
        """Upsert one per-format retention spec (PUT /v1/analytics/retention/format-specs/{format_key})."""
        return self._check(
            self.http.put(f"/v1/analytics/retention/format-specs/{quote(str(format_key), safe='')}", json=body)
        )

    def delete_retention_format_spec(self, format_key: str) -> None:
        """Delete one per-format retention spec (DELETE /v1/analytics/retention/format-specs/{format_key})."""
        r = self.http.delete(f"/v1/analytics/retention/format-specs/{quote(str(format_key), safe='')}")
        if r.is_error:
            self._check(r)

    def map_retention_timeline(self, body: dict) -> dict:
        """Map authorized retention points onto timeline events (POST /v1/analytics/retention/timeline/map)."""
        return self._check(self.http.post("/v1/analytics/retention/timeline/map", json=body))

    def list_retention_timeline_snapshots(
        self,
        *,
        job_id: str | None = None,
        publication_id: str | None = None,
        format_key: str | None = None,
        retention_status: str | None = None,
        external_video_id: str | None = None,
        limit: int = 100,
    ) -> dict:
        """List stored retention-at-timeline-events snapshots (GET /v1/analytics/retention/timeline)."""
        params: dict[str, object] = {"limit": limit}
        if job_id:
            params["job_id"] = job_id
        if publication_id:
            params["publication_id"] = publication_id
        if format_key:
            params["format_key"] = format_key
        if retention_status:
            params["retention_status"] = retention_status
        if external_video_id:
            params["external_video_id"] = external_video_id
        return self._check(self._get("/v1/analytics/retention/timeline", params=params))

    def get_retention_timeline_snapshot(self, snapshot_id: str) -> dict:
        """Inspect one retention timeline snapshot (GET /v1/analytics/retention/timeline/{snapshot_id})."""
        return self._check(self._get(f"/v1/analytics/retention/timeline/{quote(str(snapshot_id), safe='')}"))

    def get_job_retention_timeline(self, job_id: str) -> dict:
        """List retention timeline snapshots for one job (GET /v1/analytics/retention/timeline/jobs/{job_id})."""
        return self._check(self._get(f"/v1/analytics/retention/timeline/jobs/{quote(str(job_id), safe='')}"))

    def delete_retention_timeline_snapshot(self, snapshot_id: str) -> None:
        """Delete one retention timeline snapshot (DELETE /v1/analytics/retention/timeline/{snapshot_id})."""
        r = self.http.delete(f"/v1/analytics/retention/timeline/{quote(str(snapshot_id), safe='')}")
        if r.is_error:
            self._check(r)

    def intel_format_envelope_upsert(
        self,
        format_name: str,
        *,
        programmatic_min_usd: float,
        programmatic_max_usd: float,
        generative_min_usd: float,
        generative_max_usd: float,
        preferred_mode: str | None = None,
        max_budget_usd: float | None = None,
    ) -> dict:
        """Create or update a format cost envelope (PUT /v1/intel/format-envelopes/{format_name})."""
        body: dict[str, object] = {
            "programmatic_min_usd": programmatic_min_usd,
            "programmatic_max_usd": programmatic_max_usd,
            "generative_min_usd": generative_min_usd,
            "generative_max_usd": generative_max_usd,
        }
        if preferred_mode is not None:
            body["preferred_mode"] = preferred_mode
        if max_budget_usd is not None:
            body["max_budget_usd"] = max_budget_usd
        return self._check(self.http.put(f"/v1/intel/format-envelopes/{quote(str(format_name), safe='')}", json=body))

    def intel_format_envelopes_list(self) -> list[dict]:
        """List declared format cost envelopes for this tenant (GET /v1/intel/format-envelopes)."""
        return self._check(self._get("/v1/intel/format-envelopes"))

    def intel_format_envelope_get(self, format_name: str) -> dict:
        """Inspect one format cost envelope (GET /v1/intel/format-envelopes/{format_name})."""
        return self._check(self._get(f"/v1/intel/format-envelopes/{quote(str(format_name), safe='')}"))

    def intel_format_envelope_delete(self, format_name: str) -> None:
        """Delete one format cost envelope (DELETE /v1/intel/format-envelopes/{format_name})."""
        r = self.http.delete(f"/v1/intel/format-envelopes/{quote(str(format_name), safe='')}")
        if r.is_error:
            self._check(r)

    def intel_opportunities_rank(
        self,
        candidates: list[dict],
        *,
        comparable_videos: list[dict] | None = None,
        format_envelopes: list[dict] | None = None,
        channel_id: str | None = None,
        use_offline_provider: bool = False,
    ) -> dict:
        """Rank opportunity candidates against comparable videos, demand, and format envelopes."""
        body: dict[str, object] = {
            "candidates": list(candidates),
            "comparable_videos": list(comparable_videos or []),
            "format_envelopes": list(format_envelopes or []),
            "use_offline_provider": bool(use_offline_provider),
        }
        if channel_id is not None:
            body["channel_id"] = str(channel_id)
        return self._check(self.http.post("/v1/intel/opportunities/rank", json=body))

    def intel_opportunities_list(self) -> list[dict]:
        """List saved opportunity ranking reports for this tenant (GET /v1/intel/opportunities)."""
        return self._check(self._get("/v1/intel/opportunities"))

    def intel_opportunities_get(self, report_id: str) -> dict:
        """Inspect one saved opportunity ranking report (GET /v1/intel/opportunities/{report_id})."""
        return self._check(self._get(f"/v1/intel/opportunities/{quote(str(report_id), safe='')}"))

    def intel_opportunities_delete(self, report_id: str) -> None:
        """Delete one saved opportunity ranking report (DELETE /v1/intel/opportunities/{report_id})."""
        r = self.http.delete(f"/v1/intel/opportunities/{quote(str(report_id), safe='')}")
        if r.is_error:
            self._check(r)

    # ---------- Agentic Director (/v1/director/runs) ----------

    def director_run_create(self, body: dict) -> dict:
        """Start an Agentic Director production run via POST /v1/director/runs."""
        return self._check(self.http.post("/v1/director/runs", json=body, timeout=600))

    def director_runs(self, *, status: str | None = None, limit: int = 50) -> list[dict]:
        """List this tenant's Agentic Director runs via GET /v1/director/runs."""
        params: dict[str, object] = {"limit": limit}
        if status:
            params["status"] = status
        return self._check(self.http.get("/v1/director/runs", params=params))

    def director_run_status(self, run_id: str) -> dict:
        """Fetch one Agentic Director run's status, tasks, budget, and artifacts via GET /v1/director/runs/{id}."""
        return self._check(self.http.get(f"/v1/director/runs/{quote(str(run_id), safe='')}"))

    def director_run_events(self, run_id: str, *, after: int = 0, limit: int = 200) -> list[dict]:
        """Fetch live events for an Agentic Director run via GET /v1/director/runs/{id}/events."""
        return self._check(
            self.http.get(
                f"/v1/director/runs/{quote(str(run_id), safe='')}/events",
                params={"after": after, "limit": limit},
            )
        )

    def director_run_log(self, run_id: str) -> dict:
        """Fetch the full production log for an Agentic Director run via GET /v1/director/runs/{id}/log."""
        return self._check(self.http.get(f"/v1/director/runs/{quote(str(run_id), safe='')}/log"))

    def director_run_approve(
        self,
        run_id: str,
        *,
        decision: str = "approve",
        note: str = "",
        revision_instructions: str | None = None,
    ) -> dict:
        """Approve, reject, or request revision for an Agentic Director run via POST /v1/director/runs/{id}/approve."""
        body: dict[str, object] = {"decision": decision, "note": note}
        if revision_instructions is not None:
            body["revision_instructions"] = revision_instructions
        return self._check(self.http.post(f"/v1/director/runs/{quote(str(run_id), safe='')}/approve", json=body))

    def director_run_download(self, run_id: str, filename: str, dest: Path) -> Path:
        """Download a publish-kit artifact via GET /v1/director/runs/{id}/files/{filename}."""
        resp = self.http.get(
            f"/v1/director/runs/{quote(str(run_id), safe='')}/files/{quote(filename, safe='')}",
            timeout=300,
        )
        if resp.is_error:
            self._check(resp)
        out = Path(dest)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(resp.content)
        return out

    # ---------- Billing v2 (/v1/billing/plans, /v1/billing/usage, /v1/billing/topup) ----------

    def billing_plans_catalog(
        self,
        *,
        kind: str | None = None,
        interval: str | None = None,
    ) -> list[dict]:
        """Fetch configured plans, top-up packs, and self-hosted license via GET /v1/billing/plans."""
        params: dict[str, object] = {}
        if kind:
            params["kind"] = kind
        if interval:
            params["interval"] = interval
        return self._check(self._get("/v1/billing/plans", params=params or None))

    def billing_usage(
        self,
        *,
        month: str | None = None,
        ledger_limit: int = 20,
    ) -> dict:
        """Fetch caller's render minutes, AI credits, active top-ups, and ledger via GET /v1/billing/usage."""
        params: dict[str, object] = {"ledger_limit": ledger_limit}
        if month:
            params["month"] = month
        return self._check(self._get("/v1/billing/usage", params=params))

    def billing_topup(
        self,
        pack: str,
        *,
        success_path: str | None = None,
        cancel_path: str | None = None,
    ) -> dict:
        """Start a one-time Polar checkout session for a credit top-up pack via POST /v1/billing/topup."""
        body: dict[str, object] = {"pack": pack}
        if success_path is not None:
            body["success_path"] = success_path
        if cancel_path is not None:
            body["cancel_path"] = cancel_path
        return self._check(self.http.post("/v1/billing/topup", json=body))

    def billing_checkout_v2(
        self,
        plan: str,
        *,
        interval: str | None = None,
        success_path: str | None = None,
        cancel_path: str | None = None,
    ) -> dict:
        """Start a subscription or self-hosted license checkout via POST /v1/billing/checkout."""
        body: dict[str, object] = {"plan": plan}
        if interval is not None:
            body["interval"] = interval
        if success_path is not None:
            body["success_path"] = success_path
        if cancel_path is not None:
            body["cancel_path"] = cancel_path
        return self._check(self.http.post("/v1/billing/checkout", json=body))
