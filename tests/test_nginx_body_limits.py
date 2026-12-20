"""nginx's client_max_body_size must admit every upload the API itself accepts (UPS-694).

A request larger than the proxy limit gets nginx's HTML 413 page before the API can answer
with its own JSON error, so the two limits have to move together. These tests parse the
checked-in server config and resolve each path the way nginx picks a location.
"""

import re
from pathlib import Path

import video_studio.api  # noqa: F401  # api imports studio_api; load it first to avoid a circular import
from video_studio.config import Settings
from video_studio.studio_api import MULTIPART_MAX_BYTES

CONF = Path(__file__).resolve().parent.parent / "deploy" / "server" / "nginx-video-studio.conf"
DEFAULT_SERVER_LIMIT = "50m"

LOCATION_RE = re.compile(r"^\s*location\s+(?:(=|\^~|~\*|~)\s+)?(\S+)\s*\{\s*$")
BODY_RE = re.compile(r"^\s*client_max_body_size\s+(\d+)([kmg]?)\s*;\s*$", re.IGNORECASE)
UNITS = {"": 1, "k": 1024, "m": 1024**2, "g": 1024**3}


class Location:
    def __init__(self, modifier: str | None, pattern: str, limit: int | None) -> None:
        self.modifier = modifier
        self.pattern = pattern
        self.limit = limit  # explicit client_max_body_size inside the block, None if inherited


def parse_locations(text: str) -> list[Location]:
    locations: list[Location] = []
    current: tuple[str | None, str] | None = None
    limit: int | None = None
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if current is None:
            match = LOCATION_RE.match(line)
            if match:
                current = (match.group(1), match.group(2))
                limit = None
            continue
        if line.strip() == "}":
            locations.append(Location(current[0], current[1], limit))
            current = None
            continue
        body = BODY_RE.match(line)
        if body:
            limit = int(body.group(1)) * UNITS[body.group(2).lower()]
    return locations


def size_bytes(text: str) -> int:
    match = re.fullmatch(r"(\d+)([kmg]?)", text, re.IGNORECASE)
    assert match, text
    return int(match.group(1)) * UNITS[match.group(2).lower()]


def server_limit(text: str) -> int:
    # The server-level directive sits outside any location block.
    for raw in text.splitlines():
        line = raw.split("#", 1)[0]
        body = BODY_RE.match(line)
        if body and line.startswith("    client_max_body_size"):
            return int(body.group(1)) * UNITS[body.group(2).lower()]
    raise AssertionError("no server-level client_max_body_size")


def resolve(locations: list[Location], path: str) -> Location:
    """Pick the location nginx would use: exact, then ^~ prefix, then first regex, then longest prefix."""
    for loc in locations:
        if loc.modifier == "=" and path == loc.pattern:
            return loc
    prefixes = [loc for loc in locations if loc.modifier in (None, "^~") and path.startswith(loc.pattern)]
    preferential = [loc for loc in prefixes if loc.modifier == "^~"]
    if preferential:
        return max(preferential, key=lambda loc: len(loc.pattern))
    for loc in locations:
        if loc.modifier == "~" and re.search(loc.pattern, path):
            return loc
        if loc.modifier == "~*" and re.search(loc.pattern, path, re.IGNORECASE):
            return loc
    return max(prefixes, key=lambda loc: len(loc.pattern))


def effective_limit(text: str, path: str) -> int:
    loc = resolve(parse_locations(text), path)
    return loc.limit if loc.limit is not None else server_limit(text)


def test_studio_multipart_is_admitted_at_the_proxy() -> None:
    text = CONF.read_text()
    for path in ("/v1/studio/media", "/v1/studio/projects/abc/clips", "/v1/studio/media/import"):
        assert effective_limit(text, path) >= MULTIPART_MAX_BYTES, path


def test_asset_upload_is_admitted_at_the_proxy() -> None:
    text = CONF.read_text()
    asset_max = Settings.model_fields["asset_max_bytes"].default
    for path in ("/v1/assets", "/v1/assets/my-clip.mp4"):
        assert effective_limit(text, path) >= asset_max, path


def test_resumable_uploads_keep_the_default_limit() -> None:
    text = CONF.read_text()
    assert effective_limit(text, "/v1/uploads") == size_bytes(DEFAULT_SERVER_LIMIT)
    assert effective_limit(text, "/v1/uploads/abc/complete") == size_bytes(DEFAULT_SERVER_LIMIT)


def test_server_default_is_unchanged() -> None:
    assert server_limit(CONF.read_text()) == size_bytes(DEFAULT_SERVER_LIMIT)
