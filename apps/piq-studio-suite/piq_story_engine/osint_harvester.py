"""
8-Connector Public-Record & Deep-Web OSINT Harvester (v2 — `piq-researcher`)

Zero-Key Public Databases (active immediately out of the box):
1. SEC EDGAR Full-Text Search (`efts.sec.gov`) — 10-K, 10-Q, 8-K, DEF 14A, Form 4
2. U.S. Federal Register (`federalregister.gov/api/v1`) — DOJ/SEC/FTC/Fed notices & rules
3. Internet Archive Digital Library (`archive.org/advancedsearch.php`) — transcripts & gov docs
4. Wayback Machine CDX Server (`web.archive.org/cdx/search/cdx`) — historical/deleted snapshots
5. GDELT 2.0 Global Broadcast & Investigative News API (`api.gdeltproject.org/api/v2/doc/doc`)

Optional `.env` Connectors (auto-enabled whenever keys exist in `~/.gemini/.env` or `.env`):
6. CourtListener / RECAP Federal Dockets & Oral Arguments (`COURTLISTENER_API_KEY`)
7. Tavily / Exa Neural Search (`TAVILY_API_KEY`, `EXA_API_KEY`)
8. Firecrawl Markdown Scraper & Perplexity Sonar (`FIRECRAWL_API_KEY`, `PERPLEXITY_API_KEY`)
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional

from .schemas import ContradictionPair, EvidenceFact, EvidenceVault

SEC_USER_AGENT = "PowerInQuestionInvestigativeBot/2.0 (editorial-research@powerinquestion.org)"


def load_env_keys() -> Dict[str, str]:
    keys: Dict[str, str] = dict(os.environ)
    for env_path in [Path.cwd() / ".env", Path.home() / ".gemini" / ".env"]:
        try:
            if not env_path.exists():
                continue
            lines = env_path.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        for line in lines:
                s = line.strip()
                if s and not s.startswith("#") and "=" in s:
                    k, v = s.split("=", 1)
                    keys.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    return keys


class PublicRecordOSINTHarvester:
    """Multi-agency public record & archival OSINT harvester."""

    def __init__(self, timeout_sec: float = 12.0):
        self.timeout_sec = timeout_sec
        self.env = load_env_keys()

    def _http_get_json(self, url: str, headers: Optional[Dict[str, str]] = None) -> Optional[dict | list]:
        req_headers = {"User-Agent": SEC_USER_AGENT, "Accept": "application/json"}
        if headers:
            req_headers.update(headers)
        req = urllib.request.Request(url, headers=req_headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                return json.loads(resp.read().decode("utf-8", errors="ignore"))
        except Exception:
            return None

    def _http_post_json(self, url: str, payload: dict, headers: Dict[str, str]) -> Optional[dict]:
        data = json.dumps(payload).encode("utf-8")
        req_headers = {"Content-Type": "application/json", "User-Agent": SEC_USER_AGENT, **headers}
        req = urllib.request.Request(url, data=data, headers=req_headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                return json.loads(resp.read().decode("utf-8", errors="ignore"))
        except Exception:
            return None

    def search_sec_edgar(self, query: str, limit: int = 8) -> List[EvidenceFact]:
        q = urllib.parse.quote(query)
        url = f"https://efts.sec.gov/LATEST/search-index?q={q}&forms=10-K,10-Q,8-K,DEF%2014A,4"
        data = self._http_get_json(url)
        facts: List[EvidenceFact] = []
        if not isinstance(data, dict):
            return facts
        for idx, h in enumerate(data.get("hits", {}).get("hits", [])[:limit], 1):
            src = h.get("_source", {})
            ciks = src.get("ciks", [""])
            raw_adsh = src.get("adsh", "")
            adsh = raw_adsh.replace("-", "")
            entity = (src.get("display_names") or ["SEC Registrant"])[0]
            form = src.get("form", "Filing")
            f_date = src.get("file_date", "Unknown Date")
            cik_clean = str(ciks[0]).lstrip("0") if ciks and ciks[0] else ""
            doc_url = (
                f"https://www.sec.gov/Archives/edgar/data/{cik_clean}/{adsh}/{raw_adsh}-index.htm"
                if (cik_clean and adsh and raw_adsh)
                else "https://www.sec.gov/edgar/searchedgar/companysearch"
            )
            facts.append(
                EvidenceFact(
                    fact_id=f"SEC_{idx:02d}",
                    category="sec_filing",
                    entity=entity,
                    date=f_date,
                    claim_or_finding=f"SEC Form {form} disclosure filed by {entity}",
                    exact_figure_or_quote=f"Accession {raw_adsh} ({form})",
                    source_title=f"SEC EDGAR {form} ({f_date})",
                    source_url=doc_url,
                    high_cpm_vertical="institutional_finance_sec",
                )
            )
        return facts

    def search_federal_register(self, query: str, limit: int = 6) -> List[EvidenceFact]:
        q = urllib.parse.quote(query)
        url = f"https://www.federalregister.gov/api/v1/documents.json?conditions%5Bterm%5D={q}&per_page={limit}"
        data = self._http_get_json(url)
        facts: List[EvidenceFact] = []
        if not isinstance(data, dict):
            return facts
        for idx, doc in enumerate(data.get("results", [])[:limit], 1):
            agencies = ", ".join(a.get("name", "") for a in doc.get("agencies", []) if a.get("name")) or "Federal Agency"
            facts.append(
                EvidenceFact(
                    fact_id=f"FEDREG_{idx:02d}",
                    category="federal_register",
                    entity=agencies,
                    date=doc.get("publication_date", ""),
                    claim_or_finding=doc.get("title", "Regulatory Notice"),
                    exact_figure_or_quote=(doc.get("abstract") or doc.get("title") or "")[:280],
                    source_title=f"Federal Register Doc {doc.get('document_number', '')}",
                    source_url=doc.get("html_url", "https://www.federalregister.gov/"),
                    high_cpm_vertical="regulatory_compliance_law",
                )
            )
        return facts

    def search_internet_archive(self, query: str, limit: int = 6) -> List[EvidenceFact]:
        q = urllib.parse.quote(query)
        url = (
            f"https://archive.org/advancedsearch.php?q={q}"
            f"&fl%5B%5D=identifier&fl%5B%5D=title&fl%5B%5D=date&fl%5B%5D=description&fl%5B%5D=mediatype"
            f"&rows={limit}&page=1&output=json"
        )
        data = self._http_get_json(url)
        facts: List[EvidenceFact] = []
        if not isinstance(data, dict):
            return facts
        for idx, d in enumerate(data.get("response", {}).get("docs", [])[:limit], 1):
            ident = d.get("identifier", "")
            desc = d.get("description", "")
            if isinstance(desc, list):
                desc = " ".join(str(x) for x in desc)
            facts.append(
                EvidenceFact(
                    fact_id=f"ARCHIVE_{idx:02d}",
                    category="wayback_archive",
                    entity=d.get("mediatype", "archival_record"),
                    date=str(d.get("date", ""))[:10],
                    claim_or_finding=str(d.get("title", "Archival Record")),
                    exact_figure_or_quote=str(desc)[:260],
                    source_title=f"Internet Archive: {d.get('title', ident)}",
                    source_url=f"https://archive.org/details/{ident}",
                    high_cpm_vertical="archival_governance",
                )
            )
        return facts

    def search_wayback_cdx_snapshots(self, target_domain_or_url: str, limit: int = 5) -> List[EvidenceFact]:
        """Finds historical Wayback Machine snapshots (including HTTP 200 captures of later-deleted pages)."""
        if not target_domain_or_url or "." not in target_domain_or_url:
            return []
        q = urllib.parse.quote(target_domain_or_url)
        url = (
            f"https://web.archive.org/cdx/search/cdx?url={q}&output=json"
            f"&filter=statuscode:200&collapse=digest&limit={limit}"
        )
        rows = self._http_get_json(url)
        facts: List[EvidenceFact] = []
        if not isinstance(rows, list) or len(rows) <= 1:
            return facts
        for idx, row in enumerate(rows[1 : limit + 1], 1):
            if len(row) < 3:
                continue
            ts, orig_url = str(row[1]), str(row[2])
            iso_d = f"{ts[:4]}-{ts[4:6]}-{ts[6:8]}" if len(ts) >= 8 else ts
            wb_url = f"https://web.archive.org/web/{ts}/{orig_url}"
            facts.append(
                EvidenceFact(
                    fact_id=f"WAYBACK_{idx:02d}",
                    category="wayback_archive",
                    entity=orig_url.split("/")[2] if "//" in orig_url else orig_url,
                    date=iso_d,
                    claim_or_finding=f"Historical Wayback Machine snapshot of {orig_url}",
                    exact_figure_or_quote=f"Captured {iso_d} (CDX timestamp {ts})",
                    source_title=f"Wayback Snapshot ({iso_d})",
                    source_url=wb_url,
                )
            )
        return facts

    def search_gdelt_investigative_news(self, query: str, limit: int = 6) -> List[EvidenceFact]:
        """Queries GDELT 2.0 Global Document & Broadcast Index (zero API key required)."""
        q = urllib.parse.quote(query)
        url = f"https://api.gdeltproject.org/api/v2/doc/doc?query={q}&mode=ArtList&maxrecords={limit}&format=json"
        data = self._http_get_json(url)
        facts: List[EvidenceFact] = []
        if not isinstance(data, dict):
            return facts
        for idx, art in enumerate(data.get("articles", [])[:limit], 1):
            seen = str(art.get("seendate", ""))
            iso_d = f"{seen[:4]}-{seen[4:6]}-{seen[6:8]}" if len(seen) >= 8 else seen
            facts.append(
                EvidenceFact(
                    fact_id=f"GDELT_{idx:02d}",
                    category="journalism",
                    entity=art.get("domain", "News Archive"),
                    date=iso_d,
                    claim_or_finding=art.get("title", "Broadcast/Press Report"),
                    exact_figure_or_quote=f"Source domain: {art.get('domain', '')} ({iso_d})",
                    source_title=art.get("title", "GDELT Indexed Report"),
                    source_url=art.get("url", ""),
                )
            )
        return facts

    def search_courtlistener_dockets(self, query: str, limit: int = 6) -> List[EvidenceFact]:
        token = self.env.get("COURTLISTENER_API_KEY", "")
        if not token:
            return []
        q = urllib.parse.quote(query)
        url = f"https://www.courtlistener.com/api/rest/v4/search/?q={q}&type=r"
        data = self._http_get_json(url, headers={"Authorization": f"Token {token}"})
        facts: List[EvidenceFact] = []
        if not isinstance(data, dict):
            return facts
        for idx, item in enumerate(data.get("results", [])[:limit], 1):
            abs_url = item.get("absolute_url", "")
            facts.append(
                EvidenceFact(
                    fact_id=f"DOCKET_{idx:02d}",
                    category="court_docket",
                    entity=item.get("court", "Federal Court"),
                    date=item.get("dateFiled", ""),
                    claim_or_finding=item.get("caseName", "Federal Docket"),
                    exact_figure_or_quote=f"Docket {item.get('docketNumber', '')}: {item.get('snippet', '')[:220]}",
                    source_title=f"CourtListener RECAP: {item.get('caseName', '')}",
                    source_url=f"https://www.courtlistener.com{abs_url}" if abs_url.startswith("/") else abs_url,
                    high_cpm_vertical="corporate_litigation_liability",
                )
            )
        return facts

    def search_optional_deep_web(self, query: str, limit: int = 6) -> List[EvidenceFact]:
        """Fans out to Tavily, Exa, Firecrawl, and Perplexity Sonar whenever keys exist in .env."""
        facts: List[EvidenceFact] = []

        tavily_key = self.env.get("TAVILY_API_KEY", "")
        if tavily_key:
            res = self._http_post_json(
                "https://api.tavily.com/search",
                {"api_key": tavily_key, "query": query, "search_depth": "advanced", "max_results": limit},
                headers={},
            )
            if isinstance(res, dict):
                for idx, r in enumerate(res.get("results", [])[:limit], 1):
                    facts.append(
                        EvidenceFact(
                            fact_id=f"TAVILY_{idx:02d}",
                            category="journalism",
                            entity="Tavily Deep Search",
                            date="",
                            claim_or_finding=r.get("title", ""),
                            exact_figure_or_quote=r.get("content", "")[:280],
                            source_title=r.get("title", "Web Source"),
                            source_url=r.get("url", ""),
                        )
                    )

        exa_key = self.env.get("EXA_API_KEY", "")
        if exa_key:
            res = self._http_post_json(
                "https://api.exa.ai/search",
                {"query": query, "numResults": limit, "useAutoprompt": True, "contents": {"text": {"maxCharacters": 400}}},
                headers={"x-api-key": exa_key},
            )
            if isinstance(res, dict):
                for idx, r in enumerate(res.get("results", [])[:limit], 1):
                    facts.append(
                        EvidenceFact(
                            fact_id=f"EXA_{idx:02d}",
                            category="journalism",
                            entity=r.get("author") or "Exa Neural Index",
                            date=str(r.get("publishedDate", ""))[:10],
                            claim_or_finding=r.get("title", ""),
                            exact_figure_or_quote=r.get("text", "")[:280],
                            source_title=r.get("title", "Exa Source"),
                            source_url=r.get("url", ""),
                        )
                    )

        pplx_key = self.env.get("PERPLEXITY_API_KEY", "")
        if pplx_key:
            res = self._http_post_json(
                "https://api.perplexity.ai/chat/completions",
                {
                    "model": "sonar-pro",
                    "messages": [
                        {
                            "role": "user",
                            "content": f"List primary financial filings, dates, and exact dollar figures for: {query}",
                        }
                    ],
                },
                headers={"Authorization": f"Bearer {pplx_key}"},
            )
            if isinstance(res, dict):
                citations = res.get("citations", [])
                content = (
                    res.get("choices", [{}])[0].get("message", {}).get("content", "")
                    if res.get("choices")
                    else ""
                )
                for idx, cit_url in enumerate(citations[:limit], 1):
                    facts.append(
                        EvidenceFact(
                            fact_id=f"SONAR_{idx:02d}",
                            category="journalism",
                            entity="Perplexity Sonar Citation",
                            date="",
                            claim_or_finding=f"Primary citation {idx} for {query}",
                            exact_figure_or_quote=content[:260],
                            source_title=f"Verified Citation {idx}",
                            source_url=str(cit_url),
                        )
                    )

        return facts

    def scrape_url_via_firecrawl(self, target_url: str) -> Optional[str]:
        """Scrapes full clean Markdown of complex/JS-heavy regulatory pages when FIRECRAWL_API_KEY is set."""
        fc_key = self.env.get("FIRECRAWL_API_KEY", "")
        if not fc_key or not target_url:
            return None
        res = self._http_post_json(
            "https://api.firecrawl.dev/v1/scrape",
            {"url": target_url, "formats": ["markdown"]},
            headers={"Authorization": f"Bearer {fc_key}"},
        )
        if isinstance(res, dict):
            return res.get("data", {}).get("markdown")
        return None

    def run_full_harvest(
        self,
        episode_slug: str,
        query: str,
        high_cpm_thesis: str = "",
        wayback_domain: str = "",
        extra_facts: Optional[List[EvidenceFact]] = None,
        contradictions: Optional[List[ContradictionPair]] = None,
    ) -> EvidenceVault:
        all_facts: List[EvidenceFact] = []
        tasks = [
            lambda: self.search_sec_edgar(query),
            lambda: self.search_federal_register(query),
            lambda: self.search_internet_archive(query),
            lambda: self.search_gdelt_investigative_news(query),
            lambda: self.search_wayback_cdx_snapshots(wayback_domain) if wayback_domain else [],
            lambda: self.search_courtlistener_dockets(query),
            lambda: self.search_optional_deep_web(query),
        ]
        with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
            for batch in pool.map(lambda fn: fn(), tasks):
                all_facts.extend(batch)
        if extra_facts:
            all_facts.extend(extra_facts)

        return EvidenceVault(
            episode_slug=episode_slug,
            investigation_topic=query,
            high_cpm_thesis_angle=high_cpm_thesis or (
                f"Institutional balance-sheet mechanics, fiduciary liability, and regulatory filings behind {query}"
            ),
            target_advertiser_verticals=[
                "Institutional Finance & Wealth Management",
                "Corporate Governance & M&A Advisory",
                "Enterprise Risk & Regulatory Compliance",
            ],
            competitor_blind_spots=[],
            facts=all_facts,
            contradictions=contradictions or [],
        )
