"""An in-process fake Voicebox server (the REST contract of voicebox commit 8af7efe) behind httpx.MockTransport."""

import io
import json
import math
import struct
import uuid
import wave

import httpx

PUBLIC_IP = "93.184.215.14"  # what the autouse _offline_dns fixture resolves every host to


def wav_bytes(ms: int = 600, rate: int = 24000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        n = rate * ms // 1000
        w.writeframes(b"".join(struct.pack("<h", int(8000 * math.sin(i / 8))) for i in range(n)))
    return buf.getvalue()


class FakeVoicebox:
    def __init__(self, host: str = "vb.example.com", token: str | None = None, profiles=None, polls: int = 1):
        self.host, self.token, self.polls = host, token, polls
        self.profiles = (
            profiles
            if profiles is not None
            else [
                {
                    "id": "p-heart",
                    "name": "Heart",
                    "language": "en",
                    "voice_type": "preset",
                    "default_engine": "kokoro",
                },
                {"id": "p-clone", "name": "My clone", "language": "fr", "voice_type": "cloned"},
            ]
        )
        self.requests: list[httpx.Request] = []
        self.generations: dict[str, dict] = {}
        self.fail_generation: str | None = None
        self.down = False
        self.audio = wav_bytes()

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.down:
            raise httpx.ConnectError("connection refused", request=request)
        assert request.url.host == PUBLIC_IP, "the client must connect to the address it checked"
        assert request.headers["host"] == self.host
        if self.token and request.headers.get("authorization") != f"Bearer {self.token}":
            return httpx.Response(401, json={"detail": "unauthorized"})
        path, method = request.url.path, request.method
        if path == "/health":
            return httpx.Response(200, json={"status": "healthy", "model_loaded": False, "gpu_type": "MPS"})
        if path == "/":
            return httpx.Response(200, json={"message": "voicebox API", "version": "0.6.0"})
        if path == "/profiles":
            return httpx.Response(200, json=self.profiles)
        if path == "/generate" and method == "POST":
            body = json.loads(request.content)
            if not any(p["id"] == body["profile_id"] for p in self.profiles):
                return httpx.Response(404, json={"detail": "Profile not found"})
            gid = str(uuid.uuid4())
            self.generations[gid] = {"body": body, "polls": 0}
            return httpx.Response(200, json={"id": gid, "status": "generating"})
        if path.startswith("/history/"):
            g = self.generations.get(path.rsplit("/", 1)[1])
            if g is None:
                return httpx.Response(404, json={"detail": "Generation not found"})
            g["polls"] += 1
            if self.fail_generation:
                return httpx.Response(200, json={"status": "failed", "error": self.fail_generation})
            return httpx.Response(200, json={"status": "completed" if g["polls"] >= self.polls else "generating"})
        if path.startswith("/audio/"):
            return httpx.Response(200, content=self.audio, headers={"content-type": "audio/wav"})
        return httpx.Response(404, json={"detail": "Not Found"})
