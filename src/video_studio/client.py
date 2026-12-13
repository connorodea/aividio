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
    ) -> None:
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after
        self.code = code


@dataclass
class ClientConfig:
    url: str
    api_key: str

    @classmethod
    def load(cls) -> "ClientConfig":
        url = os.environ.get("VS_API_URL")
        key = os.environ.get("VS_API_KEY")
        if CONFIG_PATH.exists():
            data = json.loads(CONFIG_PATH.read_text())
            url, key = url or data.get("url"), key or data.get("api_key")
        if not url or not key:
            raise ClientError("not logged in: run `video-studio login --url <api> ` or set VS_API_URL and VS_API_KEY")
        return cls(url.rstrip("/"), key)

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
    def __init__(self, cfg: ClientConfig, http: httpx.Client | None = None) -> None:
        self.cfg = cfg
        self.http = http or httpx.Client(
            base_url=cfg.url, timeout=30, headers={"Authorization": f"Bearer {cfg.api_key}"}
        )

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
            raise ClientError(
                f"HTTP {r.status_code}: {detail}",
                status=r.status_code,
                retry_after=float(retry) if retry and retry.replace(".", "", 1).isdigit() else None,
                code=code if isinstance(code, str) else None,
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
        webhook_url: str | None = None,
        preset_id: str | None = None,
        brand_kit_id: str | None = None,
    ) -> dict:
        """Only options that are set are sent, so the server's defaults apply otherwise. With a preset or brand kit
        the default template "bold" is not sent, so the saved template can apply; name another template to override."""
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else {}
        options = {
            "visuals": visuals,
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
    ) -> dict:
        body = {"name": name, "topics": topics, "template": template}
        body.update({k: v for k, v in (("voice", voice), ("speed", speed), ("visuals", visuals)) if v is not None})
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
                raise ClientError(f"job {job_id} still {job['status']} after {timeout_s:.0f}s")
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
        with httpx.stream("GET", url, timeout=120) as r:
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

    # ---------- mcp parity helpers ----------

    def preset(self, preset_id: str) -> dict:
        return self._check(self._get(f"/v1/presets/{quote(preset_id, safe='')}"))

    def update_preset(self, preset_id: str, *, name: str | None = None, config: dict | None = None) -> dict:
        body = {k: v for k, v in (("name", name), ("config", config)) if v is not None}
        return self._check(self.http.patch(f"/v1/presets/{quote(preset_id, safe='')}", json=body))

    def get_upload(self, upload_id: str) -> dict:
        return self._check(self._get(f"/v1/uploads/{quote(upload_id, safe='')}"))

    def write_script(self, topic: str, script: str | None = None) -> dict:
        body = {"topic": topic, **({"script": script} if script is not None else {})}
        return self._check(self.http.post("/v1/scripts", json=body, timeout=120))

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

    def save_creative_element(self, manifest: dict) -> dict:
        return self._check(self.http.post("/v1/creative/elements", json=manifest))

    def resolve_creative_element(
        self,
        library_id: str,
        design_id: str,
        revision: int,
        sha256: str,
        values: dict | None = None,
    ) -> dict:
        path = "/".join(quote(str(part), safe="") for part in (library_id, design_id, revision))
        body: dict = {"sha256": sha256}
        if values is not None:
            body["values"] = values
        return self._check(self.http.post(f"/v1/creative/elements/{path}/resolve", json=body))

    def agent_create_conversation(self, title: str | None = None, project_id: str | None = None) -> dict:
        body = {k: v for k, v in (("title", title), ("project_id", project_id)) if v is not None}
        return self._check(self.http.post("/v1/agent/conversations", json=body))

    def agent_conversations(self, limit: int = 50) -> list:
        return self._check(self._get("/v1/agent/conversations", params={"limit": limit}))

    def agent_conversation(self, conversation_id: str) -> dict:
        return self._check(self._get(f"/v1/agent/conversations/{quote(conversation_id, safe='')}"))

    def agent_send_message(self, conversation_id: str, text: str, *, wait: bool = False) -> dict:
        return self._check(
            self.http.post(
                f"/v1/agent/conversations/{quote(conversation_id, safe='')}/messages",
                params={"wait": str(wait).lower()},
                json={"text": text},
                timeout=300 if wait else 30,
            )
        )

    def agent_events_page(self, conversation_id: str, after: int = 0, limit: int = 200) -> list:
        return self._check(
            self._get(
                f"/v1/agent/conversations/{quote(conversation_id, safe='')}/events",
                params={"after": after, "limit": limit},
            )
        )

    def agent_runs(self, conversation_id: str, limit: int = 50) -> list:
        return self._check(
            self._get(f"/v1/agent/conversations/{quote(conversation_id, safe='')}/runs", params={"limit": limit})
        )

    def agent_interrupt(self, conversation_id: str, run_id: str) -> dict:
        cid, rid = quote(conversation_id, safe=""), quote(run_id, safe="")
        return self._check(self.http.post(f"/v1/agent/conversations/{cid}/runs/{rid}/interrupt"))

    def agent_steer(self, conversation_id: str, run_id: str, text: str) -> dict:
        cid, rid = quote(conversation_id, safe=""), quote(run_id, safe="")
        return self._check(self.http.post(f"/v1/agent/conversations/{cid}/runs/{rid}/steer", json={"text": text}))

    def agent_answer_run(self, conversation_id: str, run_id: str, approve: bool, *, wait: bool = False) -> dict:
        cid, rid = quote(conversation_id, safe=""), quote(run_id, safe="")
        return self._check(
            self.http.post(
                f"/v1/agent/conversations/{cid}/runs/{rid}/answer",
                params={"wait": str(wait).lower()},
                json={"approve": approve},
                timeout=300 if wait else 30,
            )
        )

    def agent_actions(self, conversation_id: str, run_id: str | None = None, limit: int = 100) -> list:
        params: dict = {"limit": limit}
        if run_id is not None:
            params["run_id"] = run_id
        return self._check(
            self._get(f"/v1/agent/conversations/{quote(conversation_id, safe='')}/actions", params=params)
        )

    def agent_trace_page(self, conversation_id: str, limit: int = 20) -> list:
        return self._check(
            self._get(f"/v1/agent/conversations/{quote(conversation_id, safe='')}/trace", params={"limit": limit})
        )

    def agent_outcomes_page(self, conversation_id: str, limit: int = 50) -> list:
        return self._check(
            self._get(f"/v1/agent/conversations/{quote(conversation_id, safe='')}/outcomes", params={"limit": limit})
        )

    def agent_cancel_outcome(self, conversation_id: str, outcome_id: str) -> dict:
        cid, oid = quote(conversation_id, safe=""), quote(outcome_id, safe="")
        return self._check(self.http.post(f"/v1/agent/conversations/{cid}/outcomes/{oid}/cancel"))

    def agent_set_grants(self, conversation_id: str, tools: list[str]) -> dict:
        return self._check(
            self.http.put(
                f"/v1/agent/conversations/{quote(conversation_id, safe='')}/grants",
                json={"tools": tools},
            )
        )

    def agent_set_tool_modes(self, conversation_id: str, modes: dict[str, str]) -> dict:
        return self._check(
            self.http.put(
                f"/v1/agent/conversations/{quote(conversation_id, safe='')}/tool-modes",
                json={"modes": modes},
            )
        )

    def agent_tools(self, conversation_id: str | None = None) -> list:
        params = {"conversation_id": conversation_id} if conversation_id is not None else None
        return self._check(self._get("/v1/agent/tools", params=params))

    def agent_costs(self, month: str | None = None) -> dict:
        params = {"month": month} if month is not None else None
        return self._check(self._get("/v1/agent/costs", params=params))

    def agent_memory(self) -> list:
        return self._check(self._get("/v1/agent/memory"))

    def agent_add_memory(self, text: str) -> dict:
        return self._check(self.http.post("/v1/agent/memory", json={"text": text}))

    def agent_delete_memory(self, note_id: str) -> dict:
        return self._check(self.http.delete(f"/v1/agent/memory/{quote(note_id, safe='')}"))

    def agent_schedules(self, limit: int = 50) -> list:
        return self._check(self._get("/v1/agent/schedules", params={"limit": limit}))

    def agent_schedule(self, schedule_id: str) -> dict:
        return self._check(self._get(f"/v1/agent/schedules/{quote(schedule_id, safe='')}"))

    def agent_create_schedule(self, body: dict) -> dict:
        return self._check(self.http.post("/v1/agent/schedules", json=body))

    def agent_schedule_action(self, schedule_id: str, action: str) -> dict:
        return self._check(self.http.post(f"/v1/agent/schedules/{quote(schedule_id, safe='')}/{action}"))

    def agent_schedule_occurrences(self, schedule_id: str, limit: int = 50) -> list:
        return self._check(
            self._get(f"/v1/agent/schedules/{quote(schedule_id, safe='')}/occurrences", params={"limit": limit})
        )

    def agent_alerts(self, unread: bool = False, limit: int = 50) -> list:
        return self._check(self._get("/v1/agent/alerts", params={"unread": str(unread).lower(), "limit": limit}))

    def agent_read_alert(self, alert_id: str) -> dict:
        return self._check(self.http.post(f"/v1/agent/alerts/{quote(alert_id, safe='')}/read"))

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
