"""Explicit, read-only commissioning probe for Instagram's public JPEG endpoint.

This verifies a single *existing* generated image from outside the web server
without generating content, altering queue state or contacting Meta. Retrieval
pins a vetted public IP while preserving TLS SNI/hostname verification.
"""

from __future__ import annotations

import hashlib
from contextlib import closing
import http.client
import io
import ipaddress
import re
import socket
import sqlite3
import ssl
import time
from pathlib import Path
from urllib.parse import urlsplit

from PIL import Image

_MAX_BYTES = 15_000_000
_REQUIRED_SIZE = (1080, 1350)
_TIMEOUT = 8
_TOTAL_DEADLINE_SECONDS = 20


def _decode_generated_jpeg(data: bytes) -> None:
    """Require fully decodable single-frame RGB JPEG with feed-post dimensions."""
    try:
        with Image.open(io.BytesIO(data)) as image:
            if (image.format != "JPEG" or image.size != _REQUIRED_SIZE
                    or image.mode != "RGB" or getattr(image, "n_frames", 1) != 1):
                raise ValueError("Media must be a 1080x1350 single-frame RGB JPEG")
            image.load()
    except (OSError, Image.DecompressionBombError) as exc:
        raise ValueError("Media bytes are not a valid complete JPEG") from None


def _public_endpoint(origin: str, post_id: str) -> tuple[str, str, list[str]]:
    """Validate HTTPS and every DNS answer before attempting any connection."""
    if not isinstance(origin, str) or not origin or len(origin) > 4096:
        raise ValueError("Configure a public HTTPS media origin before probing")
    if any(ord(ch) < 33 or ch == "\\x7f" for ch in origin) or "\\\\" in origin:
        raise ValueError("Public media origin contains unsafe characters")
    try:
        parsed = urlsplit(origin)
        hostname = (parsed.hostname or "").rstrip(".").lower()
        port = parsed.port
    except ValueError:
        raise ValueError("Public media origin is invalid") from None
    if (parsed.scheme != "https" or not hostname or parsed.username is not None
            or parsed.password is not None or parsed.query or parsed.fragment
            or parsed.path not in ("", "/") or port not in (None, 443)
            or hostname == "localhost"
            or hostname.endswith((".localhost", ".local", ".internal", ".lan"))):
        raise ValueError("Public media origin must be a public HTTPS host on port 443")
    try:
        literal = ipaddress.ip_address(hostname)
    except ValueError:
        literal = None
    if literal is None and "." not in hostname:
        raise ValueError("Public media hostname is not globally routable")
    try:
        answers = socket.getaddrinfo(hostname, 443, type=socket.SOCK_STREAM)
        addresses = list(dict.fromkeys(item[4][0].split("%", 1)[0] for item in answers))
        if (not addresses or len(addresses) > 64 or any(
                not ipaddress.ip_address(ip).is_global for ip in addresses)):
            raise ValueError("Public media DNS must resolve only to global IP addresses")
    except (OSError, UnicodeError, IndexError):
        raise ValueError("Public media DNS resolution failed") from None
    except ValueError:
        raise ValueError("Public media DNS returned an unsafe address") from None
    return hostname, f"/media/{post_id}.jpg", addresses


def _download_public_jpeg(host: str, path: str, addresses: list[str], max_bytes: int) -> bytes:
    """No redirects, proxies or second DNS lookup. Verify TLS for the original host."""
    # A separate DNS lookup within HTTPSConnection would permit a rebinding
    # between the safety decision and the socket. Connect to the vetted IP.
    # HTTPSConnection still verifies the certificate against 'host' using SNI.
    connection = http.client.HTTPSConnection(
        host, port=443, timeout=_TIMEOUT, context=ssl.create_default_context()
    )
    pinned_ip = addresses[0]
    connection._create_connection = lambda _addr, timeout, source_address=None: socket.create_connection(
        (pinned_ip, 443), timeout=timeout, source_address=source_address
    )
    try:
        connection.request("GET", path, headers={
            "Accept": "image/jpeg",
            "Accept-Encoding": "identity",
            "Connection": "close",
            "User-Agent": "FacelessIGMediaProbe/1.0",
        })
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError("Public media must return HTTP 200 directly, without redirects")
        content_type = (response.getheader("Content-Type") or "").split(";", 1)[0].strip().lower()
        if content_type != "image/jpeg":
            raise ValueError("Public media must use the image/jpeg Content-Type")
        content_length = response.getheader("Content-Length")
        if content_length:
            try:
                declared = int(content_length)
            except ValueError:
                raise ValueError("Public media has an invalid Content-Length") from None
            if declared < 0 or declared > max_bytes:
                raise ValueError("Public media size does not match the generated image")
        # Incremental reads enforce both a byte ceiling and an overall deadline.
        # read1 returns after at most one buffered read rather than waiting for
        # an entire image, so slow-drip servers cannot stall commissioning forever.
        deadline = time.monotonic() + _TOTAL_DEADLINE_SECONDS
        payload = bytearray()
        while len(payload) <= max_bytes:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError("Public media retrieval exceeded its deadline")
            transport = connection.sock
            if transport is None:
                transport = getattr(getattr(response.fp, "raw", None), "_sock", None)
            if transport is not None:
                transport.settimeout(min(_TIMEOUT, remaining))
            part = response.read1(min(65_536, max_bytes + 1 - len(payload)))
            if not part:
                break
            payload.extend(part)
        if len(payload) > max_bytes:
            raise ValueError("Public media exceeds the safe response limit")
        return bytes(payload)
    except (OSError, ssl.SSLError, http.client.HTTPException) as exc:
        raise ValueError("Unable to retrieve the public media over verified HTTPS") from None
    finally:
        connection.close()


def probe_public_media(config: dict, post_id: str) -> dict:
    """Read one saved post and compare its canonical JPEG to HTTPS-served bytes.

    The queue is opened mode=ro; this method never invokes Store, creates a
    media file, changes a status, or contacts Instagram.
    """
    if not isinstance(post_id, str) or re.fullmatch(r"[a-f0-9]{16}", post_id) is None:
        raise ValueError("Expected a 16-character lowercase hexadecimal post ID")
    data_dir = Path(config["data_dir"])
    database = data_dir / "state.sqlite3"
    if not database.is_file() or database.is_symlink():
        raise ValueError("An existing state database is required for a media probe")
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        try:
            row = db.execute(
                "SELECT page_id, status, image_path FROM posts WHERE id=?", (post_id,)
            ).fetchone()
        except sqlite3.Error:
            raise ValueError("Unable to inspect the existing post state") from None
    if not row:
        raise ValueError("The selected post does not exist")
    enabled = {page["id"] for page in config["pages"] if page.get("enabled", True) is True}
    if row[0] not in enabled:
        raise ValueError("The selected post belongs to a disabled or unknown page")

    image_path = data_dir / "media" / f"{post_id}.jpg"
    if (Path(row[2]).resolve() != image_path.resolve() or image_path.parent.is_symlink()
            or image_path.is_symlink() or not image_path.is_file()):
        raise ValueError("The saved post does not reference an existing managed JPEG")
    with image_path.open("rb") as file:
        original = file.read(_MAX_BYTES + 1)
    if not original or len(original) > _MAX_BYTES:
        raise ValueError("The generated JPEG exceeds the allowed size")
    _decode_generated_jpeg(original)

    host, path, addresses = _public_endpoint(config.get("public_base_url", ""), post_id)
    actual = _download_public_jpeg(host, path, addresses, len(original))
    if hashlib.sha256(actual).digest() != hashlib.sha256(original).digest():
        raise ValueError("Public media bytes differ from the saved generated JPEG")
    _decode_generated_jpeg(actual)
    return {
        "post_id": post_id,
        "post_status": row[1],
        "verified": True,
        "bytes": len(actual),
        "sha256": hashlib.sha256(actual).hexdigest(),
        "content_type": "image/jpeg",
        "dimensions": [1080, 1350],
        "host": host,
        "remote_http_status": 200,
        "queue_modified": False,
        "instagram_publication_checked": False,
        "note": "A successful probe does not guarantee Meta can fetch the image from its network.",
    }
