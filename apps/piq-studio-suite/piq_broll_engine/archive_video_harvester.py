"""
6-Connector Public-Domain & Archival Video Harvester (`archive_video_harvester.py`)
Integrated with ROI 8 `~/.cache/piq_archival_vault/` zero-bandwidth fingerprint cache.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .archival_vault_index import SharedArchivalVault
from .schemas import ArchivalVideoCandidate


def _load_user_env() -> Dict[str, str]:
    merged = dict(os.environ)
    for env_p in (Path.home() / ".gemini" / ".env", Path.cwd() / ".env"):
        try:
            if not env_p.exists():
                continue
            lines = env_p.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        for raw_line in lines:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                if line.startswith("export "):
                    line = line[len("export ") :].strip()
                k, v = line.split("=", 1)
                merged.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    return merged


class MultiArchiveVideoHarvester:
    USER_AGENT = "PowerInQuestionArchivalProducer/2.0 (Documentary Editorial Research; contact: production@powerinquestion.media)"

    def __init__(self, cache_dir: Path, shared_vault: Optional[SharedArchivalVault] = None):
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.env = _load_user_env()
        self.vault = shared_vault or SharedArchivalVault()
        self._query_cache: Dict[Tuple[str, int], List[ArchivalVideoCandidate]] = {}

    def _http_get_json(self, url: str, extra_headers: Optional[Dict[str, str]] = None, timeout: float = 5.0):
        headers = {
            "User-Agent": self.USER_AGENT,
            "Api-User-Agent": self.USER_AGENT,
            "Accept": "application/json",
        }
        if extra_headers:
            headers.update(extra_headers)
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8", errors="ignore"))
        except Exception:
            return None

    def search_internet_archive_movies(self, query: str, limit: int = 5) -> List[ArchivalVideoCandidate]:
        q_expr = f'({query}) AND mediatype:(movies) AND NOT collection:(opensource_Audio)'
        params = urllib.parse.urlencode(
            {
                "q": q_expr,
                "fl[]": ["identifier", "title", "licenseurl", "downloads"],
                "sort[]": "downloads desc",
                "rows": str(limit),
                "page": "1",
                "output": "json",
            },
            doseq=True,
        )
        data = self._http_get_json(f"https://archive.org/advancedsearch.php?{params}", timeout=6.0)
        docs = (data or {}).get("response", {}).get("docs", [])
        results: List[ArchivalVideoCandidate] = []

        def _fetch_ia_doc(idx_doc):
            idx, doc = idx_doc
            ident = doc.get("identifier", "")
            if not ident:
                return None
            meta = self._http_get_json(f"https://archive.org/metadata/{urllib.parse.quote(ident)}", timeout=5.0)
            files = (meta or {}).get("files", [])
            mp4_files = [
                f for f in files
                if str(f.get("name", "")).lower().endswith(".mp4")
                and not str(f.get("name", "")).lower().endswith(".ia.mp4")
            ] or [f for f in files if str(f.get("name", "")).lower().endswith(".mp4")]
            if not mp4_files:
                return None
            best_f = mp4_files[0]["name"]
            dl_url = f"https://archive.org/download/{urllib.parse.quote(ident)}/{urllib.parse.quote(best_f)}"
            return ArchivalVideoCandidate(
                candidate_id=f"ia_{ident[:24]}_{idx}",
                provider="internet_archive",
                title=str(doc.get("title") or ident),
                page_url=f"https://archive.org/details/{ident}",
                download_url=dl_url,
                license_label=str(doc.get("licenseurl") or "Internet Archive Public/Archival"),
                relevance_score=round(10.0 - idx * 0.4, 2),
                tags=query.lower().split()[:5],
            )

        with ThreadPoolExecutor(max_workers=min(4, max(1, len(docs[:limit])))) as ex:
            for cand in ex.map(_fetch_ia_doc, enumerate(docs[:limit], 1)):
                if cand is not None:
                    results.append(cand)
        return results

    def search_wikimedia_commons_videos(self, query: str, limit: int = 5) -> List[ArchivalVideoCandidate]:
        params = urllib.parse.urlencode(
            {
                "action": "query",
                "generator": "search",
                "gsrnamespace": "6",
                "gsrsearch": f"filetype:video {query}",
                "gsrlimit": str(limit),
                "prop": "imageinfo",
                "iiprop": "url|size|mime|extmetadata",
                "format": "json",
            }
        )
        data = self._http_get_json(f"https://commons.wikimedia.org/w/api.php?{params}")
        pages = sorted(
            ((data or {}).get("query", {}).get("pages", {})).values(),
            key=lambda p: p.get("index", 999),
        )
        results: List[ArchivalVideoCandidate] = []
        for idx, page in enumerate(pages[:limit], 1):
            iinfo = (page.get("imageinfo") or [{}])[0]
            dl_url = iinfo.get("url", "")
            mime = str(iinfo.get("mime", "")).lower()
            if not dl_url or ("video" not in mime and not dl_url.lower().endswith((".webm", ".mp4", ".ogv"))):
                continue
            ext_meta = iinfo.get("extmetadata") or {}
            lic = (ext_meta.get("LicenseShortName") or {}).get("value", "Wikimedia Free License")
            results.append(
                ArchivalVideoCandidate(
                    candidate_id=f"wc_{page.get('pageid', idx)}",
                    provider="wikimedia_commons",
                    title=str(page.get("title", "File:CommonsVideo")).replace("File:", ""),
                    page_url=str(iinfo.get("descriptionurl") or dl_url),
                    download_url=dl_url,
                    license_label=re.sub(r"<[^>]+>", "", str(lic)),
                    relevance_score=round(9.5 - idx * 0.4, 2),
                    tags=query.lower().split()[:5],
                )
            )
        return results

    def search_loc_moving_images(self, query: str, limit: int = 4) -> List[ArchivalVideoCandidate]:
        params = urllib.parse.urlencode({"q": query, "fo": "json", "c": str(limit)})
        data = self._http_get_json(f"https://www.loc.gov/film-and-videos/?{params}")
        items = (data or {}).get("results", [])
        results: List[ArchivalVideoCandidate] = []
        for idx, item in enumerate(items[:limit], 1):
            resources = item.get("resources") or []
            mp4_url = ""
            for res in (resources if isinstance(resources, list) else []):
                if not isinstance(res, dict):
                    continue
                files_val = res.get("files")
                if not isinstance(files_val, list):
                    continue
                for f_list in files_val:
                    for f_obj in (f_list if isinstance(f_list, list) else []):
                        if isinstance(f_obj, dict) and str(f_obj.get("mimetype", "")).lower() == "video/mp4" and f_obj.get("url"):
                            mp4_url = f_obj["url"]
                            break
            if not mp4_url:
                continue
            results.append(
                ArchivalVideoCandidate(
                    candidate_id=f"loc_{idx}",
                    provider="loc_gov",
                    title=str(item.get("title", "Library of Congress Film")),
                    page_url=str(item.get("id") or mp4_url),
                    download_url=mp4_url,
                    license_label="Library of Congress Public Domain",
                    relevance_score=round(9.2 - idx * 0.4, 2),
                    tags=query.lower().split()[:5],
                )
            )
        return results

    def search_nara_catalog_v2(self, query: str, limit: int = 4) -> List[ArchivalVideoCandidate]:
        headers = {}
        if self.env.get("NARA_API_KEY"):
            headers["x-api-key"] = self.env["NARA_API_KEY"]
        params = urllib.parse.urlencode({"q": query, "typeOfMaterials": "Moving Images", "limit": str(limit)})
        data = self._http_get_json(f"https://catalog.archives.gov/api/v2/records/search?{params}", extra_headers=headers)
        hits = ((data or {}).get("body") or {}).get("hits", {}).get("hits", [])
        results: List[ArchivalVideoCandidate] = []
        for idx, h in enumerate(hits[:limit], 1):
            rec = h.get("_source", {}).get("record", {})
            na_id = rec.get("naId", idx)
            objs = rec.get("digitalObjects") or []
            mp4_obj = next(
                (o for o in objs if str(o.get("objectUrl", "")).lower().endswith(".mp4")),
                None,
            )
            if not mp4_obj:
                continue
            results.append(
                ArchivalVideoCandidate(
                    candidate_id=f"nara_{na_id}",
                    provider="nara_v2",
                    title=str(rec.get("title", f"NARA Record {na_id}")),
                    page_url=f"https://catalog.archives.gov/id/{na_id}",
                    download_url=str(mp4_obj["objectUrl"]),
                    license_label="U.S. National Archives Public Domain",
                    relevance_score=round(9.4 - idx * 0.4, 2),
                    tags=query.lower().split()[:5],
                )
            )
        return results

    def search_optional_stock_apis(self, query: str, limit: int = 3) -> List[ArchivalVideoCandidate]:
        results: List[ArchivalVideoCandidate] = []
        pexels_key = self.env.get("PEXELS_API_KEY", "")
        if pexels_key:
            params = urllib.parse.urlencode({"query": query, "per_page": str(limit), "orientation": "landscape"})
            data = self._http_get_json(
                f"https://api.pexels.com/v1/videos/search?{params}",
                extra_headers={"Authorization": pexels_key},
            )
            for idx, v in enumerate((data or {}).get("videos", [])[:limit], 1):
                vfiles = sorted(
                    [f for f in (v.get("video_files") or []) if f.get("width", 0) >= 1280],
                    key=lambda x: abs(int(x.get("height", 1080)) - 1080),
                )
                if vfiles:
                    results.append(
                        ArchivalVideoCandidate(
                            candidate_id=f"pexels_{v.get('id', idx)}",
                            provider="pexels",
                            title=f"Pexels Editorial Atmosphere ({query})",
                            page_url=str(v.get("url") or vfiles[0]["link"]),
                            download_url=str(vfiles[0]["link"]),
                            license_label="Pexels License",
                            relevance_score=round(6.8 - idx * 0.3, 2),
                            tags=query.lower().split()[:5],
                        )
                    )

        pixabay_key = self.env.get("PIXABAY_API_KEY", "")
        if pixabay_key:
            params = urllib.parse.urlencode({"key": pixabay_key, "q": query, "per_page": str(limit), "video_type": "film"})
            data = self._http_get_json(f"https://pixabay.com/api/videos/?{params}")
            for idx, hit in enumerate((data or {}).get("hits", [])[:limit], 1):
                med = (hit.get("videos") or {}).get("large") or (hit.get("videos") or {}).get("medium")
                if med and med.get("url"):
                    results.append(
                        ArchivalVideoCandidate(
                            candidate_id=f"pixabay_{hit.get('id', idx)}",
                            provider="pixabay",
                            title=f"Pixabay Film ({hit.get('tags', query)})",
                            page_url=str(hit.get("pageURL") or med["url"]),
                            download_url=str(med["url"]),
                            license_label="Pixabay Content License",
                            relevance_score=round(6.5 - idx * 0.3, 2),
                            tags=query.lower().split()[:5],
                        )
                    )
        return results

    def search_all_archives(self, query: str, per_source_limit: int = 3) -> List[ArchivalVideoCandidate]:
        cache_key = (query.strip().lower(), per_source_limit)
        if cache_key in self._query_cache:
            return list(self._query_cache[cache_key])

        candidates: List[ArchivalVideoCandidate] = []
        # ROI 8: Prepend zero-bandwidth local hits from `~/.cache/piq_archival_vault/`!
        for v_hit in self.vault.query_semantic_matches(query, limit=per_source_limit):
            candidates.append(
                ArchivalVideoCandidate(
                    candidate_id=v_hit.vault_id,
                    provider="piq_archival_vault",
                    title=v_hit.title,
                    page_url=v_hit.source_url or v_hit.clip_path,
                    download_url=v_hit.clip_path,
                    license_label="Local Deduplicated Archival Vault",
                    relevance_score=11.0,
                    tags=v_hit.tags,
                )
            )
        search_fns = [
            self.search_internet_archive_movies,
            self.search_wikimedia_commons_videos,
            self.search_loc_moving_images,
            self.search_nara_catalog_v2,
            self.search_optional_stock_apis,
        ]
        with ThreadPoolExecutor(max_workers=len(search_fns)) as ex:
            futures = [ex.submit(fn, query, per_source_limit) for fn in search_fns]
            for fut in as_completed(futures):
                try:
                    candidates.extend(fut.result() or [])
                except Exception:
                    pass
        candidates.sort(key=lambda c: c.relevance_score, reverse=True)
        self._query_cache[cache_key] = list(candidates)
        return candidates

    def download_candidate_to_cache(
        self, candidate: ArchivalVideoCandidate, max_section_sec: float = 14.0
    ) -> Optional[Path]:
        safe_id = re.sub(r"[^a-zA-Z0-9_\-]", "_", candidate.candidate_id)[:48]
        out_mp4 = self.cache_dir / f"{safe_id}.mp4"
        fail_marker = self.cache_dir / f"{safe_id}.failed"
        if out_mp4.exists() and out_mp4.stat().st_size > 12000:
            return out_mp4
        if fail_marker.exists():
            return None

        # ROI 8: Check global `~/.cache/piq_archival_vault/` before hitting the network!
        vault_hit = self.vault.lookup_by_source(candidate.candidate_id, candidate.page_url or candidate.download_url)
        if vault_hit and vault_hit.exists():
            shutil.copy2(vault_hit, out_mp4)
            return out_mp4

        dl_url = candidate.download_url
        if Path(dl_url).exists():
            return Path(dl_url)

        st = max(0.0, candidate.start_sec)
        en = candidate.end_sec if candidate.end_sec > st + 3.0 else (st + max_section_sec)

        if dl_url.lower().endswith((".mp4", ".webm", ".mov", ".ogv")):
            try:
                proc = subprocess.run(
                    [
                        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                        "-user_agent", self.USER_AGENT,
                        "-rw_timeout", "7000000",
                        "-ss", f"{st:.2f}", "-t", f"{max(6.5, en - st):.2f}",
                        "-i", dl_url,
                        "-vf", "scale=1920:1080:flags=lanczos",
                        "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "16", "-pix_fmt", "yuv420p",
                        str(out_mp4),
                    ],
                    check=False,
                    capture_output=True,
                    timeout=14.0,
                )
            except subprocess.TimeoutExpired:
                proc = None
                out_mp4.unlink(missing_ok=True)
            if proc and proc.returncode == 0 and out_mp4.exists() and out_mp4.stat().st_size > 12000:
                self.vault.register_clip(
                    out_mp4,
                    provider=candidate.provider,
                    source_url=candidate.page_url or dl_url,
                    title=candidate.title,
                    tags_text=" ".join(candidate.tags),
                    candidate_id=candidate.candidate_id,
                )
                return out_mp4

        try:
            subprocess.run(
                [
                    "yt-dlp",
                    "--quiet", "--no-warnings",
                    "--socket-timeout", "8",
                    "-f", "bestvideo[height<=1080][ext=mp4]/best[height<=1080]",
                    "--download-sections", f"*{st:.2f}-{en:.2f}",
                    "-o", str(out_mp4),
                    dl_url,
                ],
                check=False,
                capture_output=True,
                timeout=16.0,
            )
        except subprocess.TimeoutExpired:
            out_mp4.unlink(missing_ok=True)
        if out_mp4.exists() and out_mp4.stat().st_size > 12000:
            self.vault.register_clip(
                out_mp4,
                provider=candidate.provider,
                source_url=candidate.page_url or dl_url,
                title=candidate.title,
                tags_text=" ".join(candidate.tags),
                candidate_id=candidate.candidate_id,
            )
            return out_mp4
        fail_marker.write_text("failed", encoding="utf-8")
        return None
