"""The issuing partner's exact host grant applies to the source and every redirect."""

from urllib.parse import urlsplit
from uuid import UUID

from video_studio.config import get_settings


def allows_source(partner_id: UUID, url: str) -> bool:
    if not url.startswith("https://") or any(c.isspace() or not c.isprintable() or c == "\\" for c in url):
        return False
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return False
    return bool(
        host
        and host.isascii()
        and parts.username is None
        and parts.password is None
        and port in (None, 443)
        and "#" not in url
        and parts.netloc.lower() in (host, f"{host}:443")
        and host in get_settings().descript_partner_hosts.get(partner_id, set())
    )
