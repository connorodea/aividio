"""Scout Bot: discovers new long-form episodes from YouTube channels, playlists, or Podcast RSS feeds."""

from __future__ import annotations

import http.client
import json
import re
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import dataclass

from .netguard import request_bytes, validate_and_pin_url

_YT_CHANNEL_ID_RE = re.compile(r"^UC[A-Za-z0-9_-]{20,30}$")
_HTTP_URL_RE = re.compile(r"^https?://", re.IGNORECASE)
_MEDIA_NS = "http://search.yahoo.com/mrss/"


@dataclass(frozen=True)
class ScoutItem:
    """A discovered long-form source candidate."""

    item_id: str
    title: str
    url: str
    published_at: str = ""


def parse_feed_xml(xml_text: str) -> list[ScoutItem]:
    """Parse Atom (YouTube channel feed) or RSS 2.0 (Podcast <enclosure> / <media:content>) XML into ScoutItems."""
    cleaned = xml_text.lstrip("\ufeff")
    if re.search(r"<!\s*(DOCTYPE|ENTITY)\b", cleaned, re.IGNORECASE):
        raise ValueError("XML DTD/entity declarations are not allowed in feeds")
    root = ET.fromstring(cleaned)
    items: list[ScoutItem] = []

    # Atom feed (e.g. https://www.youtube.com/feeds/videos.xml?channel_id=UC...)
    ns = {"atom": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}
    for entry in root.findall("atom:entry", ns):
        vid_el = entry.find("yt:videoId", ns)
        id_el = entry.find("atom:id", ns)
        title_el = entry.find("atom:title", ns)
        pub_el = entry.find("atom:published", ns)
        link_el = entry.find("atom:link[@rel='alternate']", ns)
        if link_el is None:
            link_el = entry.find("atom:link", ns)
        url = (link_el.attrib.get("href", "") if link_el is not None else "").strip()
        vid_txt = vid_el.text.strip() if (vid_el is not None and vid_el.text) else ""
        id_txt = id_el.text.strip() if (id_el is not None and id_el.text) else ""
        vid = vid_txt or id_txt or url
        if vid_txt and not url:
            url = f"https://www.youtube.com/watch?v={vid_txt}"
        if url and _HTTP_URL_RE.match(url):
            title_txt = title_el.text.strip() if (title_el is not None and title_el.text) else ""
            pub_txt = pub_el.text.strip() if (pub_el is not None and pub_el.text) else ""
            items.append(
                ScoutItem(
                    item_id=vid,
                    title=title_txt or url,
                    url=url,
                    published_at=pub_txt,
                )
            )
    if items:
        return items

    # RSS 2.0 feed (Podcasts & Media RSS)
    for item in root.findall(".//item"):
        guid_el = item.find("guid")
        title_el = item.find("title")
        pub_el = item.find("pubDate")
        enc_el = item.find("enclosure")
        media_el = item.find(f"{{{_MEDIA_NS}}}content")
        link_el = item.find("link")
        media_url = (
            (enc_el.attrib.get("url", "") if enc_el is not None else "").strip()
            or (media_el.attrib.get("url", "") if media_el is not None else "").strip()
            or (link_el.text.strip() if link_el is not None and link_el.text else "")
        )
        if not media_url or not _HTTP_URL_RE.match(media_url):
            continue
        guid_txt = guid_el.text.strip() if (guid_el is not None and guid_el.text) else ""
        title_txt = title_el.text.strip() if (title_el is not None and title_el.text) else ""
        pub_txt = pub_el.text.strip() if (pub_el is not None and pub_el.text) else ""
        item_id = guid_txt or media_url
        items.append(
            ScoutItem(
                item_id=item_id,
                title=title_txt or media_url,
                url=media_url,
                published_at=pub_txt,
            )
        )
    return items


def scout_feed(feed_url: str, source_type: str = "podcast_rss", limit: int = 5) -> list[ScoutItem]:
    """Fetch and parse a YouTube channel RSS, Podcast RSS, or yt-dlp playlist."""
    normalized = (feed_url or "").strip()
    if (
        source_type == "youtube_channel"
        and "youtube.com/feeds/videos.xml" not in normalized
        and "://" not in normalized
        and "/" not in normalized
    ):
        if not _YT_CHANNEL_ID_RE.fullmatch(normalized):
            raise ValueError("youtube_channel ID must match UC[A-Za-z0-9_-]{20,30}")
        normalized = f"https://www.youtube.com/feeds/videos.xml?channel_id={normalized}"
    if not normalized.startswith(("https://", "http://")):
        raise ValueError("feed_url must use http:// or https://")

    validate_and_pin_url(normalized, allow_http=True, allow_loopback=False)
    safe_limit = max(1, min(50, int(limit)))

    if source_type == "playlist" or ("youtube.com/" in normalized and "feeds/videos.xml" not in normalized):
        try:
            proc = subprocess.run(
                ["yt-dlp", "--flat-playlist", "--playlist-end", str(safe_limit), "-J", "--", normalized],
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("playlist scout timed out") from exc
        except OSError as exc:
            raise RuntimeError(f"playlist scout failed: {exc}") from exc
        if proc.returncode != 0:
            raise RuntimeError(f"playlist scout failed (yt-dlp exit {proc.returncode})")
        if not proc.stdout.strip():
            return []
        data = json.loads(proc.stdout)
        if not isinstance(data, dict):
            raise RuntimeError("playlist scout returned invalid metadata")
        entries = data.get("entries")
        if entries is None:
            return []
        if not isinstance(entries, list):
            raise RuntimeError("playlist scout returned invalid entries")
        out: list[ScoutItem] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            raw_id = str(entry.get("id") or "").strip()
            eurl = str(entry.get("url") or "").strip()
            eid = raw_id or eurl
            if eid and not _HTTP_URL_RE.match(eurl):
                eurl = f"https://www.youtube.com/watch?v={eid}"
            if eurl and _HTTP_URL_RE.match(eurl):
                title_txt = str(entry.get("title") or "").strip()
                out.append(ScoutItem(item_id=eid or eurl, title=title_txt or eurl, url=eurl))
                if len(out) >= safe_limit:
                    break
        return out

    try:
        resp = request_bytes(
            normalized,
            headers={"User-Agent": "ClipBot/1.0"},
            allow_http=True,
            allow_loopback=False,
            timeout_s=25.0,
            max_bytes=2 * 1024 * 1024,
            max_retries=2,
        )
    except (OSError, TimeoutError, http.client.HTTPException) as exc:
        raise RuntimeError(f"feed fetch failed: {exc}") from exc
    if not (200 <= resp.status < 300):
        raise RuntimeError(f"feed fetch failed with HTTP {resp.status}")
    xml_text = resp.body.decode("utf-8", errors="replace")
    try:
        return parse_feed_xml(xml_text)[:safe_limit]
    except ET.ParseError as exc:
        raise ValueError("feed XML is malformed") from exc
