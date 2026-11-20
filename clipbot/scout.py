"""Scout Bot: discovers new long-form episodes from YouTube channels, playlists, or Podcast RSS feeds."""

from __future__ import annotations

import json
import re
import subprocess
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass


@dataclass(frozen=True)
class ScoutItem:
    """A discovered long-form source candidate."""

    item_id: str
    title: str
    url: str
    published_at: str = ""


def parse_feed_xml(xml_text: str) -> list[ScoutItem]:
    """Parse Atom (YouTube channel feed) or RSS 2.0 (Podcast <enclosure> feed) XML into ScoutItems."""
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
        link_el = entry.find("atom:link[@rel='alternate']", ns) or entry.find("atom:link", ns)
        url = link_el.attrib.get("href", "") if link_el is not None else ""
        vid = (vid_el.text if vid_el is not None else None) or (id_el.text if id_el is not None else None) or url
        if vid and not url and vid_el is not None:
            url = f"https://www.youtube.com/watch?v={vid}"
        if url:
            items.append(
                ScoutItem(
                    item_id=str(vid).strip(),
                    title=(title_el.text or url).strip() if title_el is not None else url,
                    url=url.strip(),
                    published_at=(pub_el.text or "").strip() if pub_el is not None else "",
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
        link_el = item.find("link")
        media_url = (enc_el.attrib.get("url", "") if enc_el is not None else "") or (
            link_el.text.strip() if link_el is not None and link_el.text else ""
        )
        if not media_url:
            continue
        item_id = (guid_el.text.strip() if guid_el is not None and guid_el.text else media_url)
        items.append(
            ScoutItem(
                item_id=item_id,
                title=(title_el.text.strip() if title_el is not None and title_el.text else media_url),
                url=media_url,
                published_at=(pub_el.text.strip() if pub_el is not None and pub_el.text else ""),
            )
        )
    return items


def scout_feed(feed_url: str, source_type: str = "podcast_rss", limit: int = 5) -> list[ScoutItem]:
    """Fetch and parse a YouTube channel RSS, Podcast RSS, or yt-dlp playlist."""
    normalized = feed_url.strip()
    if source_type == "youtube_channel" and "youtube.com/feeds/videos.xml" not in normalized:
        if normalized.startswith("UC") and "/" not in normalized:
            normalized = f"https://www.youtube.com/feeds/videos.xml?channel_id={normalized}"
    if not normalized.startswith(("https://", "http://")):
        raise ValueError("feed_url must use http:// or https://")

    if source_type == "playlist" or ("youtube.com/" in normalized and "feeds/videos.xml" not in normalized):
        proc = subprocess.run(
            ["yt-dlp", "--flat-playlist", "--playlist-end", str(limit), "-J", "--", normalized],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            data = json.loads(proc.stdout)
            out: list[ScoutItem] = []
            for entry in (data.get("entries") or [])[:limit]:
                eid = str(entry.get("id") or entry.get("url") or "")
                eurl = str(entry.get("url") or "")
                if eid and not eurl.startswith("http"):
                    eurl = f"https://www.youtube.com/watch?v={eid}"
                if eurl:
                    out.append(ScoutItem(item_id=eid or eurl, title=str(entry.get("title") or eurl), url=eurl))
            return out

    req = urllib.request.Request(normalized, headers={"User-Agent": "ClipBot/1.0"})
    with urllib.request.urlopen(req, timeout=25) as resp:
        xml_text = resp.read().decode("utf-8", errors="replace")
    return parse_feed_xml(xml_text)[:limit]
