"""HTTP client for the Video Studio API plus local CLI config."""

import json
import os
import stat
import time
from dataclasses import dataclass
from pathlib import Path

import httpx

CONFIG_PATH = Path(os.environ.get("VS_CLI_CONFIG", Path.home() / ".config" / "video-studio" / "config.json"))


class ClientError(RuntimeError):
    pass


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
        tmp.write_text(json.dumps({"url": self.url, "api_key": self.api_key}))
        tmp.chmod(stat.S_IRUSR | stat.S_IWUSR)
        tmp.replace(CONFIG_PATH)
        return CONFIG_PATH


class Client:
    def __init__(self, cfg: ClientConfig, http: httpx.Client | None = None) -> None:
        self.cfg = cfg
        self.http = http or httpx.Client(base_url=cfg.url, timeout=30,
                                         headers={"Authorization": f"Bearer {cfg.api_key}"})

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
            try:
                detail = r.json().get("detail")
            except ValueError:
                detail = r.text[:200]
            raise ClientError(f"HTTP {r.status_code}: {detail}")
        return r.json()

    def health(self) -> dict:
        return self._check(self._get("/health"))

    def create_job(self, topic: str, idempotency_key: str | None = None, template: str = "bold") -> dict:
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else {}
        return self._check(self.http.post("/v1/jobs", json={"topic": topic, "template": template}, headers=headers))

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

    def templates(self) -> list:
        return self._check(self._get("/v1/templates"))

    def create_batch(self, name: str, topics: list[str], template: str = "bold") -> dict:
        return self._check(self.http.post("/v1/batches", json={"name": name, "topics": topics, "template": template}))

    def batch(self, batch_id: str) -> dict:
        return self._check(self._get(f"/v1/batches/{batch_id}"))

    def job(self, job_id: str) -> dict:
        return self._check(self._get(f"/v1/jobs/{job_id}"))

    def jobs(self, limit: int = 20) -> list:
        return self._check(self._get("/v1/jobs", params={"limit": limit}))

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
