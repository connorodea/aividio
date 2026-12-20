"""Polite, cached HTTP for the public evidence APIs (PubMed, ClinicalTrials.gov, openFDA).

Responses are cached on disk per request (URL + sorted params) with a TTL, so a retried job or a second video on
the same peptide does not hit the APIs again. Each host gets a minimum interval between requests; 429 and 5xx
responses and network errors are retried with backoff. None of these APIs needs a key.
"""

import hashlib
import json
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path

import httpx

from video_studio.providers.base import ProviderError

USER_AGENT = "video-studio-research/1.0 (+https://github.com/connorodea/video-studio)"
_RETRY_STATUS = frozenset({408, 429, 500, 502, 503, 504})
# NCBI allows 3 requests/s without an API key; the others publish no stricter limit, so stay well under it.
MIN_INTERVAL_S = {"eutils.ncbi.nlm.nih.gov": 0.4, "clinicaltrials.gov": 0.25, "api.fda.gov": 0.25}


class CachedHttp:
    def __init__(
        self,
        cache_dir: Path | None,
        ttl_s: int = 7 * 86400,
        client: httpx.Client | None = None,
        timeout_s: float = 20.0,
        retries: int = 3,
        sleep: Callable[[float], None] = time.sleep,
        deadline: Callable[[], float | None] = lambda: None,
    ) -> None:
        self._cache_dir, self._ttl_s = cache_dir, ttl_s
        self._client = client or httpx.Client(headers={"User-Agent": USER_AGENT}, follow_redirects=True)
        self._timeout_s, self._retries, self._sleep = timeout_s, retries, sleep
        self._deadline = deadline  # seconds left in the job's research budget, or None
        self._last: dict[str, float] = {}
        self._lock = threading.Lock()
        self.requests = 0  # network requests actually made (cache misses), for the report

    def _key(self, url: str, params: dict) -> Path | None:
        if self._cache_dir is None:
            return None
        raw = json.dumps([url, sorted((k, str(v)) for k, v in params.items())])
        digest = hashlib.sha256(raw.encode()).hexdigest()
        return self._cache_dir / digest[:2] / f"{digest}.json"

    def _cached(self, path: Path | None) -> dict | None:
        if path is None or not path.is_file():
            return None
        try:
            entry = json.loads(path.read_text())
        except (OSError, ValueError):
            return None
        if time.time() - entry.get("t", 0) > self._ttl_s:
            return None
        return entry

    def _store(self, path: Path | None, status: int, text: str) -> None:
        if path is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps({"t": time.time(), "status": status, "text": text}))
        os.replace(tmp, path)

    def _wait_turn(self, host: str) -> None:
        interval = MIN_INTERVAL_S.get(host, 0.25)
        with self._lock:
            now = time.monotonic()
            wait = self._last.get(host, 0.0) + interval - now
            self._last[host] = max(now, self._last.get(host, 0.0) + interval)
        if wait > 0:
            self._sleep(wait)

    def get(self, url: str, params: dict, ok_statuses: frozenset[int] = frozenset({200})) -> tuple[int, str]:
        """GET with cache. Returns (status, body) for statuses in `ok_statuses`; raises ProviderError otherwise."""
        path = self._key(url, params)
        hit = self._cached(path)
        if hit is not None:
            return hit["status"], hit["text"]
        host = httpx.URL(url).host
        last_error = "no attempt made"
        for attempt in range(self._retries + 1):
            left = self._deadline()
            if left is not None and left <= 0:
                raise ProviderError("research time limit reached while fetching evidence", retryable=False)
            timeout = self._timeout_s if left is None else max(1.0, min(self._timeout_s, left))
            self._wait_turn(host)
            self.requests += 1
            try:
                resp = self._client.get(url, params=params, timeout=timeout)
            except httpx.RequestError as exc:
                last_error = f"{type(exc).__name__}"
            else:
                if resp.status_code in ok_statuses:
                    self._store(path, resp.status_code, resp.text)
                    return resp.status_code, resp.text
                if resp.status_code not in _RETRY_STATUS:
                    detail = " ".join(resp.text.split())[:200]
                    raise ProviderError(f"{host} responded with HTTP {resp.status_code}: {detail}", retryable=False)
                last_error = f"HTTP {resp.status_code}"
                retry_after = resp.headers.get("Retry-After", "")
                if retry_after.isdigit() and attempt < self._retries:
                    self._sleep(min(int(retry_after), 30))
                    continue
            if attempt < self._retries:
                self._sleep(min(2**attempt, 8))
        raise ProviderError(f"{host} unavailable after {self._retries + 1} attempts ({last_error})", retryable=True)
