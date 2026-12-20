"""Voicebox (https://github.com/jamiepine/voicebox, MIT) as a bring-your-own narrator, over its REST API only.

Each tenant runs their own Voicebox and gives us its https URL (docs/VOICEBOX.md); we never host it. The URL is
user-supplied and the worker shares a network with Postgres and Redis, so every request is guarded:

- https only, and the host must resolve to public addresses only (netguard.public_addresses);
- the name is resolved once per request and the connection goes to that address (TLS still verifies the name), so a
  DNS answer that changes between the check and the connect (DNS rebinding) cannot reach an internal address;
- redirects are followed by hand, at most MAX_REDIRECTS, each target checked the same way; the bearer token is sent
  only to the configured host;
- connect and read timeouts, and a size cap on every response body.

Contract used (voicebox commit 8af7efe): GET /health, GET / (version), GET /profiles, POST /generate,
GET /history/{id} (status), GET /audio/{id}.
"""

import re
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

from video_studio import ingest
from video_studio.audio import SAMPLE_RATE
from video_studio.proc import OutputLimitExceeded, run_bounded
from video_studio.providers import netguard
from video_studio.providers.base import ProviderError

MAX_REDIRECTS = 3
JSON_CAP_BYTES = 2_000_000
AUDIO_CAP_BYTES = 50_000_000
MAX_PROFILES = 500
PROFILE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
# Languages POST /generate accepts (voicebox backend/models.py GenerationRequest.language).
LANGUAGES = frozenset("zh en ja ko de fr ru pt es it he ar da el fi hi ms nl no pl sv sw tr".split())
_REDIRECTS = {301, 302, 303, 307, 308}
# Tests swap in an in-process fake Voicebox here. Not a setting, so no deployment can turn it on.
_test_transport: httpx.BaseTransport | None = None


def normalize_base_url(raw: str) -> str:
    """The canonical form of a Voicebox base URL, or ValueError saying what is wrong with it."""
    raw = (raw or "").strip()
    if len(raw) > 2048:
        raise ValueError("Voicebox URL is too long")
    try:
        parts = urlsplit(raw)
    except ValueError as exc:
        raise ValueError("Voicebox URL is not a valid URL") from exc
    if parts.scheme.lower() != "https":
        raise ValueError(
            "Voicebox URL must start with https:// — expose a local Voicebox through an https tunnel "
            "(for example cloudflared); see docs/VOICEBOX.md"
        )
    if not parts.hostname:
        raise ValueError("Voicebox URL has no host")
    if parts.username or parts.password:
        raise ValueError("put the token in the token field, not in the URL")
    if parts.query or parts.fragment:
        raise ValueError("Voicebox URL must not have a query or fragment")
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError("Voicebox URL has an invalid port") from exc
    host = parts.hostname.lower()
    netloc = (f"[{host}]" if ":" in host else host) + (f":{port}" if port and port != 443 else "")
    return urlunsplit(("https", netloc, parts.path.rstrip("/"), "", ""))


def host_label(base_url: str) -> str:
    """Host (and port) for messages: names the server without the token or path."""
    return urlsplit(base_url).netloc


def check_public(base_url: str) -> None:
    """Refuse a URL whose host does not resolve to public addresses only (save-time check)."""
    parts = urlsplit(base_url)
    netguard.public_addresses(parts.hostname or "", parts.port or 443)


@dataclass(frozen=True)
class Profile:
    id: str
    name: str
    language: str
    voice_type: str
    engine: str


class VoiceboxClient:
    def __init__(
        self,
        base_url: str,
        token: str | None = None,
        *,
        connect_timeout_s: float = 5.0,
        read_timeout_s: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = normalize_base_url(base_url)
        self.host = host_label(self.base_url)
        parts = urlsplit(self.base_url)
        self._origin = (parts.hostname, parts.port or 443)
        self._token = token or None
        timeout = httpx.Timeout(read_timeout_s, connect=connect_timeout_s)
        self._http = httpx.Client(
            timeout=timeout, follow_redirects=False, transport=transport or _test_transport, trust_env=False
        )

    def close(self) -> None:
        self._http.close()

    # --- transport ----------------------------------------------------------------------------------------------

    def _send(self, method: str, path: str, *, json: dict | None = None, cap: int = JSON_CAP_BYTES):
        url = self.base_url + path
        for _hop in range(MAX_REDIRECTS + 1):
            parts = urlsplit(url)
            if parts.scheme != "https" or not parts.hostname:
                raise ProviderError(f"Voicebox at {self.host} redirected to a non-https URL", retryable=False)
            port = parts.port or 443
            ip = netguard.public_addresses(parts.hostname, port)[0]
            target = urlunsplit(
                ("https", f"[{ip}]:{port}" if ":" in ip else f"{ip}:{port}", parts.path or "/", parts.query, "")
            )
            headers = {"Host": parts.netloc, "Accept": "application/json, audio/*"}
            if self._token and (parts.hostname, port) == self._origin:
                headers["Authorization"] = f"Bearer {self._token}"
            try:
                with self._http.stream(
                    method, target, headers=headers, json=json, extensions={"sni_hostname": parts.hostname}
                ) as resp:
                    if resp.status_code in _REDIRECTS:
                        location = resp.headers.get("location")
                        if not location:
                            raise ProviderError(
                                f"Voicebox at {self.host} sent a redirect without a target", retryable=False
                            )
                        url = urljoin(url, location)
                        if resp.status_code == 303:
                            method, json = "GET", None
                        continue
                    body = bytearray()
                    for chunk in resp.iter_bytes():
                        body += chunk
                        if len(body) > cap:
                            raise ProviderError(
                                f"Voicebox at {self.host} sent more than {cap // 1_000_000} MB", retryable=False
                            )
                    return resp.status_code, resp.headers, bytes(body)
            except httpx.TimeoutException as exc:
                raise ProviderError(f"Voicebox at {self.host} timed out", retryable=True) from exc
            except httpx.TransportError as exc:
                raise ProviderError(
                    f"Voicebox at {self.host} could not be reached ({type(exc).__name__})", retryable=True
                ) from exc
        raise ProviderError(f"Voicebox at {self.host} redirected too many times", retryable=False)

    def _json(self, method: str, path: str, *, json: dict | None = None, not_found: str | None = None):
        status, _headers, body = self._send(method, path, json=json)
        self._raise_for(status, body, not_found)
        try:
            import json as _json

            return _json.loads(body)
        except ValueError as exc:
            raise ProviderError(
                f"Voicebox at {self.host} returned a response that is not JSON", retryable=False
            ) from exc

    def _raise_for(self, status: int, body: bytes, not_found: str | None) -> None:
        if 200 <= status < 300:
            return
        detail = _detail(body)
        if status in (401, 403):
            raise ProviderError(
                f"Voicebox at {self.host} refused the request (HTTP {status}); check the token in "
                "Settings → Integrations",
                retryable=False,
            )
        if status == 404 and not_found:
            raise ProviderError(f"Voicebox at {self.host}: {not_found}", retryable=False)
        retryable = status == 429 or status >= 500
        raise ProviderError(
            f"Voicebox at {self.host} returned HTTP {status}" + (f": {detail}" if detail else ""), retryable=retryable
        )

    # --- API ----------------------------------------------------------------------------------------------------

    def health(self) -> dict:
        data = self._json("GET", "/health", not_found="no /health endpoint; is this a Voicebox server?")
        if not isinstance(data, dict) or "status" not in data:
            raise ProviderError(
                f"Voicebox at {self.host} did not answer /health like a Voicebox server", retryable=False
            )
        version = None
        try:
            root = self._json("GET", "/")
            if isinstance(root, dict) and isinstance(root.get("version"), str):
                version = root["version"][:32]
        except ProviderError:
            pass  # the root path serves the web app in Docker builds; the version is optional
        return {
            "status": str(data.get("status"))[:32],
            "model_loaded": bool(data.get("model_loaded")),
            "gpu_type": data.get("gpu_type") if isinstance(data.get("gpu_type"), str) else None,
            "version": version,
        }

    def profiles(self) -> list[Profile]:
        data = self._json("GET", "/profiles")
        if not isinstance(data, list):
            raise ProviderError(f"Voicebox at {self.host} returned profiles in an unknown format", retryable=False)
        out = []
        for p in data[:MAX_PROFILES]:
            if not isinstance(p, dict) or not isinstance(p.get("id"), str) or not PROFILE_ID.match(p["id"]):
                continue
            out.append(
                Profile(
                    id=p["id"],
                    name=_text(p.get("name")) or p["id"],
                    language=_text(p.get("language"))[:8] or "en",
                    voice_type=_text(p.get("voice_type"))[:16] or "cloned",
                    engine=_text(p.get("default_engine") or p.get("preset_engine"))[:24],
                )
            )
        return out

    def generate(self, profile: Profile, text: str) -> str:
        body: dict = {"profile_id": profile.id, "text": text}
        if profile.language in LANGUAGES:
            body["language"] = profile.language
        data = self._json(
            "POST", "/generate", json=body, not_found=f"voice profile {profile.id} no longer exists on that server"
        )
        gid = data.get("id") if isinstance(data, dict) else None
        if not isinstance(gid, str) or not PROFILE_ID.match(gid):
            raise ProviderError(f"Voicebox at {self.host} did not return a generation id", retryable=False)
        return gid

    def wait(
        self,
        generation_id: str,
        deadline_s: float,
        *,
        poll_s: float = 1.0,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        end = clock() + deadline_s
        while True:
            data = self._json("GET", f"/history/{generation_id}", not_found="the generation disappeared")
            state = data.get("status") if isinstance(data, dict) else None
            if state == "completed":
                return
            if state == "failed":
                reason = _text(data.get("error"))[:200] or "no reason given"
                raise ProviderError(f"Voicebox at {self.host} failed to generate speech: {reason}", retryable=False)
            if clock() >= end:
                raise ProviderError(
                    f"Voicebox at {self.host} did not finish speech within {deadline_s:.0f}s", retryable=True
                )
            sleep(poll_s)

    def audio(self, generation_id: str) -> bytes:
        status, _h, body = self._send("GET", f"/audio/{generation_id}", cap=AUDIO_CAP_BYTES)
        self._raise_for(status, body, "the generated audio is missing")
        if not body:
            raise ProviderError(f"Voicebox at {self.host} returned empty audio", retryable=True)
        return body


def _text(v: object) -> str:
    return " ".join(v.split())[:120] if isinstance(v, str) else ""


def _detail(body: bytes) -> str:
    try:
        import json

        d = json.loads(body)
        if isinstance(d, dict) and isinstance(d.get("detail"), str):
            return d["detail"][:200]
    except ValueError:
        pass
    return ""


def to_wav(
    data: bytes, out_path: Path, *, speed: float | None = None, host: str = "Voicebox", timeout_s: int = 120
) -> Path:
    """Convert the audio a Voicebox server returned to the narration format: mono 16-bit PCM WAV at audio.SAMPLE_RATE.

    The server is the tenant's, so its bytes are untrusted: only WAV, MP3 or M4A (by magic bytes, as voiceover uploads
    are checked) reaches ffmpeg, read with that demuxer forced, local files only, under the renderer's CPU limit. A
    playlist or concat script (which would make ffmpeg open other files) is refused before ffmpeg runs.
    """
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=out_path.parent, prefix=".vb-", suffix=".bin", delete=False) as f:
        f.write(data)
        src = Path(f.name)
    try:
        demuxer = ingest.AUDIO_FAMILY_DEMUXERS[ingest.sniff_audio(src)]
    except ingest.UploadRejected:
        src.unlink(missing_ok=True)
        raise ProviderError(
            f"Voicebox at {host} returned audio that cannot be decoded: it is not WAV, MP3 or M4A", retryable=False
        ) from None
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-protocol_whitelist", "file", "-f", demuxer, "-i", str(src)]
    cmd += ["-ac", "1", "-ar", str(SAMPLE_RATE)]
    if speed is not None and speed != 1.0:
        cmd += ["-filter:a", f"atempo={speed:.3f}"]
    cmd += ["-c:a", "pcm_s16le", "-f", "wav", str(out_path)]
    try:
        proc = run_bounded(cmd, timeout=timeout_s, text=True)
    except subprocess.TimeoutExpired as exc:
        raise ProviderError(f"converting audio from {host} timed out", retryable=True) from exc
    except OutputLimitExceeded as exc:
        raise ProviderError(
            f"Voicebox at {host} returned audio that cannot be decoded: decoder output exceeded limit",
            retryable=False,
        ) from exc
    finally:
        src.unlink(missing_ok=True)
    if proc.returncode != 0 or not out_path.is_file() or out_path.stat().st_size <= 44:
        out_path.unlink(missing_ok=True)
        raise ProviderError(
            f"Voicebox at {host} returned audio that cannot be decoded: {proc.stderr.strip()[-200:]}", retryable=False
        )
    return out_path


class VoiceboxTTS:
    """TTSProvider that narrates with one profile on the tenant's own Voicebox.

    `connect` opens the client on first use (the worker reads the tenant's connection then), so a missing or broken
    connection fails the job with a clear message instead of falling back to another voice."""

    name = "voicebox"

    def __init__(
        self,
        connect: Callable[[], VoiceboxClient],
        profile_id: str,
        *,
        speed: float | None = None,
        generation_timeout_s: float = 300.0,
    ) -> None:
        self._connect = connect
        self._profile_id = profile_id
        self._speed = speed
        self._timeout_s = generation_timeout_s
        self._client: VoiceboxClient | None = None
        self._profile: Profile | None = None

    @property
    def voice(self) -> str:
        return f"voicebox:{self._profile_id}"

    @property
    def speed(self) -> float | None:
        return self._speed

    def _ready(self) -> tuple[VoiceboxClient, Profile]:
        if self._client is None:
            self._client = self._connect()
        if self._profile is None:
            found = next((p for p in self._client.profiles() if p.id == self._profile_id), None)
            if found is None:
                raise ProviderError(
                    f"Voicebox at {self._client.host} has no voice profile {self._profile_id}; pick another voice",
                    retryable=False,
                )
            self._profile = found
        return self._client, self._profile

    def synthesize(self, text: str, out_path: Path) -> Path:
        if not text.strip():
            raise ProviderError("voicebox: refusing to synthesize empty text", retryable=False)
        client, profile = self._ready()
        gid = client.generate(profile, text)
        client.wait(gid, self._timeout_s)
        return to_wav(client.audio(gid), Path(out_path), speed=self._speed, host=client.host)
