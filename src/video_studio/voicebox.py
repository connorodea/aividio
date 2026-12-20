"""A tenant's Voicebox connection (docs/VOICEBOX.md): stored URL and sealed token, profile list cache, voice ids,
previews and the job narrator. The HTTP protocol and its network guards are in providers/voicebox.py."""

import hashlib
import os
import threading
import time
import uuid
from pathlib import Path

from sqlalchemy.orm import Session

from video_studio.config import Settings
from video_studio.db import VoiceboxConnection
from video_studio.providers.base import ProviderError
from video_studio.providers.voicebox import PROFILE_ID, Profile, VoiceboxClient, VoiceboxTTS, to_wav
from video_studio.tenant_secrets import SecretError, open_

PREFIX = "voicebox:"
PREVIEW_TEXT = "Hi! This is how I sound narrating your video."


def profile_id_of(voice_id: str | None) -> str | None:
    """The Voicebox profile id in a job voice id like 'voicebox:<profile id>', else None."""
    if not voice_id or not voice_id.startswith(PREFIX):
        return None
    pid = voice_id[len(PREFIX) :]
    return pid if PROFILE_ID.match(pid) else None


def get_connection(db: Session, tenant_id: uuid.UUID) -> VoiceboxConnection | None:
    return db.get(VoiceboxConnection, tenant_id)


def client_for(settings: Settings, conn: VoiceboxConnection) -> VoiceboxClient:
    token = None
    if conn.token_sealed:
        try:
            token = open_(settings.signing_secret, conn.tenant_id, conn.token_sealed)
        except SecretError as exc:
            raise ProviderError(
                f"Voicebox token cannot be read: {exc}; enter it again in Settings", retryable=False
            ) from exc
    return VoiceboxClient(
        conn.base_url,
        token,
        connect_timeout_s=settings.voicebox_connect_timeout_s,
        read_timeout_s=settings.voicebox_read_timeout_s,
    )


# tenant id -> (expires at, connection fingerprint, profiles). Short-lived, so a profile added in Voicebox shows up
# within a minute; cleared for a tenant whenever its connection changes.
_PROFILES: dict[uuid.UUID, tuple[float, str, list[Profile]]] = {}
_PROFILES_LOCK = threading.Lock()


def _fingerprint(conn: VoiceboxConnection) -> str:
    return hashlib.sha256(f"{conn.base_url}\0{conn.token_sealed or ''}".encode()).hexdigest()[:16]


def forget(tenant_id: uuid.UUID) -> None:
    with _PROFILES_LOCK:
        _PROFILES.pop(tenant_id, None)


def profiles_for(settings: Settings, conn: VoiceboxConnection, *, refresh: bool = False) -> list[Profile]:
    fp = _fingerprint(conn)
    now = time.monotonic()
    with _PROFILES_LOCK:
        hit = _PROFILES.get(conn.tenant_id)
    if hit and not refresh and hit[0] > now and hit[1] == fp:
        return hit[2]
    client = client_for(settings, conn)
    try:
        profiles = client.profiles()
    finally:
        client.close()
    with _PROFILES_LOCK:
        _PROFILES[conn.tenant_id] = (now + settings.voicebox_profile_cache_s, fp, profiles)
    return profiles


def voice_entry(p: Profile) -> dict:
    vid = PREFIX + p.id
    return {
        "id": vid,
        "name": p.name,
        "language": p.language,
        "language_name": p.language,
        "gender": "",
        "provider": "voicebox",
        "voice_type": p.voice_type,
        "preview_url": f"/v1/voices/{vid}/preview",
    }


def check_choice(settings: Settings, db: Session, tenant_id: uuid.UUID, voice_id: str) -> str | None:
    """Why this tenant cannot narrate with this Voicebox voice, or None. ProviderError when Voicebox is unreachable."""
    pid = profile_id_of(voice_id)
    if pid is None:
        return "invalid Voicebox voice id; GET /v1/voices lists the voices"
    conn = get_connection(db, tenant_id)
    if conn is None:
        return (
            "this voice needs a Voicebox connection; add one in Settings → Integrations (PUT /v1/integrations/voicebox)"
        )
    if not any(p.id == pid for p in profiles_for(settings, conn)):
        # Neither the profile id nor the Voicebox host is repeated: both came from the caller.
        return "your Voicebox has no voice profile with that id; GET /v1/voices lists the ones it has"
    return None


def client_host(conn: VoiceboxConnection) -> str:
    from video_studio.providers.voicebox import host_label

    return host_label(conn.base_url)


def tts_for_job(settings: Settings, tenant_id: uuid.UUID, voice_id: str, speed: float | None) -> VoiceboxTTS:
    """The narrator for a job that chose a Voicebox voice. The connection is read when narration starts."""
    pid = profile_id_of(voice_id)
    if pid is None:
        raise ProviderError(f"invalid Voicebox voice id {voice_id!r}", retryable=False)

    def connect() -> VoiceboxClient:
        from video_studio.db import session_scope

        with session_scope() as db:
            conn = get_connection(db, tenant_id)
            if conn is None:
                raise ProviderError(
                    f"voice {voice_id} needs a Voicebox connection, and this account has none (it was removed?)",
                    retryable=False,
                )
            return client_for(settings, conn)

    return VoiceboxTTS(connect, pid, speed=speed, generation_timeout_s=settings.voicebox_generation_timeout_s)


_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def preview(settings: Settings, conn: VoiceboxConnection, profile_id: str) -> Path:
    """A short WAV of the tenant's Voicebox profile, generated on first request and cached for that tenant only."""
    out = (
        settings.data_dir
        / "voice-previews"
        / "voicebox"
        / str(conn.tenant_id)
        / f"{_fingerprint(conn)}-{profile_id}.wav"
    )
    if out.is_file() and out.stat().st_size > 0:
        return out
    with _LOCKS_GUARD:
        lock = _LOCKS.setdefault(str(out), threading.Lock())
    with lock:
        if out.is_file() and out.stat().st_size > 0:
            return out
        profile = next((p for p in profiles_for(settings, conn) if p.id == profile_id), None)
        if profile is None:
            raise LookupError(profile_id)
        client = client_for(settings, conn)
        tmp = out.with_name(f".{out.stem}.{os.getpid()}.{threading.get_ident()}.wav")
        try:
            gid = client.generate(profile, PREVIEW_TEXT)
            client.wait(gid, min(settings.voicebox_generation_timeout_s, 120))
            to_wav(client.audio(gid), tmp, host=client.host)
            os.replace(tmp, out)
        finally:
            tmp.unlink(missing_ok=True)
            client.close()
    return out
