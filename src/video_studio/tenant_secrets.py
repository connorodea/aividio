"""Encryption at rest for secrets a tenant gives us (for example their Voicebox bearer token).

AES-256-GCM. The key is derived with HKDF-SHA256 from VS_SIGNING_SECRET, so no second secret has to be deployed;
rotating the signing secret makes stored tenant secrets unreadable (the tenant enters them again). The tenant id is
the associated data, so a ciphertext copied to another tenant's row does not decrypt.
"""

import base64
import os
import uuid

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

PREFIX = "v1:"
_INFO = b"video-studio tenant secrets v1"


class SecretError(RuntimeError):
    """A tenant secret could not be sealed or opened."""


def _key(signing_secret: str) -> bytes:
    if not signing_secret:
        raise SecretError("VS_SIGNING_SECRET is not set, so tenant secrets cannot be stored")
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=_INFO).derive(signing_secret.encode())


def seal(signing_secret: str, tenant_id: uuid.UUID, plaintext: str) -> str:
    nonce = os.urandom(12)
    ct = AESGCM(_key(signing_secret)).encrypt(nonce, plaintext.encode(), tenant_id.bytes)
    return PREFIX + base64.urlsafe_b64encode(nonce + ct).decode()


def open_(signing_secret: str, tenant_id: uuid.UUID, sealed: str) -> str:
    if not sealed.startswith(PREFIX):
        raise SecretError("unknown tenant secret format")
    raw = base64.urlsafe_b64decode(sealed[len(PREFIX) :])
    try:
        return AESGCM(_key(signing_secret)).decrypt(raw[:12], raw[12:], tenant_id.bytes).decode()
    except (InvalidTag, ValueError) as exc:
        raise SecretError("stored tenant secret cannot be decrypted (was VS_SIGNING_SECRET rotated?)") from exc
