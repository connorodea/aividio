"""Evidence from public registries, fetched and parsed without any LLM.

- PubMed E-utilities: esearch -> efetch abstracts. The evidence level of each paper is derived from its
  publication types and MeSH headings (falling back to wording in the title/abstract when MeSH is not assigned
  yet), never from a model.
- ClinicalTrials.gov API v2: registered trials (a registration is not a result; its level says so).
- openFDA drugsfda + drug label: whether an FDA approval exists for the name, brands, and label indications.
"""

import json
import re
import xml.etree.ElementTree as ET  # noqa: S405 - NCBI XML; expat does not resolve external entities
from typing import Literal

from pydantic import BaseModel

from video_studio.providers.base import ProviderError
from video_studio.research.http import CachedHttp

EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
CTGOV = "https://clinicaltrials.gov/api/v2/studies"
MAX_NAME_CHARS = 40
OPENFDA = "https://api.fda.gov/drug"
CT_FIELDS = "NCTId,BriefTitle,OverallStatus,StartDate,StudyType,Phase,Condition,BriefSummary,HasResults"

EvidenceLevel = Literal[
    "human_rct",
    "human_trial",
    "human_observational",
    "review",
    "animal",
    "in_vitro",
    "trial_registration",
    "regulatory",
    "unknown",
]
# Strongest first. A claim's level is the strongest level among the sources it cites.
LEVEL_RANK: dict[str, int] = {
    "regulatory": 0,
    "human_rct": 1,
    "human_trial": 2,
    "human_observational": 3,
    "review": 4,
    "trial_registration": 5,
    "animal": 6,
    "in_vitro": 7,
    "unknown": 8,
}
PRECLINICAL = frozenset({"animal", "in_vitro"})
EXCERPT_CHARS = 1200


class Source(BaseModel):
    id: str  # "PMID:123", "NCT01234567", "FDA:NDA213051", "FDA-LABEL:<set id>", "FDA-SEARCH:<name>"
    kind: Literal["pubmed", "trial", "fda_approval", "fda_label", "fda_search"]
    subject: str
    title: str
    year: int | None = None
    url: str
    evidence_level: EvidenceLevel
    level_basis: str
    excerpt: str


# ---------- PubMed ----------

_RCT = {"Randomized Controlled Trial"}
_REVIEW = {"Review", "Systematic Review", "Meta-Analysis", "Scoping Review"}
_TRIAL = {
    "Clinical Trial",
    "Clinical Trial, Phase I",
    "Clinical Trial, Phase II",
    "Clinical Trial, Phase III",
    "Clinical Trial, Phase IV",
    "Controlled Clinical Trial",
    "Pragmatic Clinical Trial",
}
_OBSERVATIONAL = {"Observational Study", "Case Reports", "Comparative Study", "Multicenter Study"}
_CELL_MESH = re.compile(
    r"^(Cells, Cultured|In Vitro Techniques|Cell Line.*|Fibroblasts|Keratinocytes|Endothelial Cells)$"
)
_ANIMAL_WORDS = re.compile(
    r"\b(rats?|mice|mouse|murine|rodents?|rabbits?|pigs?|porcine|piglets?|dogs?|canine|zebrafish|sheep|horses?|"
    r"equine|primates?|monkeys?|animal models?|in vivo)\b",
    re.I,
)
_CELL_WORDS = re.compile(r"\b(in vitro|cell lines?|cultured|fibroblasts|keratinocytes|cells were|cell culture)\b", re.I)
_HUMAN_WORDS = re.compile(r"\b(patients|participants|volunteers|healthy adults|women|men|subjects with)\b", re.I)
_RANDOMISED = re.compile(r"\brandomi[sz]ed\b", re.I)


def classify_pubmed(pub_types: list[str], mesh: list[str], text: str) -> tuple[EvidenceLevel, str]:
    """Evidence level from PubMed metadata. Returns (level, basis)."""
    pt = set(pub_types)
    if pt & _RCT:
        return "human_rct", "publication_type"
    if pt & _REVIEW:
        return "review", "publication_type"
    if pt & _TRIAL:
        return "human_trial", "publication_type"
    if mesh:
        humans, animals = "Humans" in mesh, "Animals" in mesh
        cells = any(_CELL_MESH.match(m) for m in mesh)
        if animals and not humans:
            return "animal", "mesh"
        if cells and not (pt & _OBSERVATIONAL):
            return "in_vitro", "mesh"
        if humans and not animals:
            return "human_observational", "mesh"
        if animals:
            return "animal", "mesh"
    animal, cell, human = (bool(r.search(text)) for r in (_ANIMAL_WORDS, _CELL_WORDS, _HUMAN_WORDS))
    if human and _RANDOMISED.search(text) and not animal:
        return "human_rct", "text"
    if animal and not human:
        return "animal", "text"
    if cell and not human:
        return "in_vitro", "text"
    if human and not animal:
        return "human_observational", "text"
    return "unknown", "text"


def _text(el: ET.Element | None) -> str:
    return re.sub(r"\s+", " ", "".join(el.itertext())).strip() if el is not None else ""


def parse_efetch(xml_text: str, subject: str) -> list[Source]:
    try:
        root = ET.fromstring(xml_text)  # noqa: S314 - see import note
    except ET.ParseError as exc:
        raise ProviderError(f"PubMed returned unparseable XML: {exc}", retryable=True) from exc
    out: list[Source] = []
    for art in root.iter("PubmedArticle"):
        pmid = _text(art.find("MedlineCitation/PMID"))
        title = _text(art.find(".//ArticleTitle"))
        if not pmid or not title:
            continue
        parts = []
        for ab in art.findall(".//Abstract/AbstractText"):
            label, body = ab.get("Label"), _text(ab)
            parts.append(f"{label}: {body}" if label else body)
        abstract = " ".join(parts)
        year_el = art.find(".//JournalIssue/PubDate/Year")
        year_txt = _text(year_el) or _text(art.find(".//JournalIssue/PubDate/MedlineDate"))[:4]
        pub_types = [_text(p) for p in art.findall(".//PublicationTypeList/PublicationType")]
        mesh = [_text(m) for m in art.findall(".//MeshHeadingList/MeshHeading/DescriptorName")]
        level, basis = classify_pubmed(pub_types, mesh, f"{title} {abstract}")
        out.append(
            Source(
                id=f"PMID:{pmid}",
                kind="pubmed",
                subject=subject,
                title=title,
                year=int(year_txt) if year_txt.isdigit() else None,
                url=f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
                evidence_level=level,
                level_basis=basis,
                excerpt=(abstract or "(no abstract)")[:EXCERPT_CHARS],
            )
        )
    return out


def _eutils_params(extra: dict, email: str) -> dict:
    params = {"tool": "video-studio", **extra}
    if email:
        params["email"] = email
    return params


def pubmed_search(http: CachedHttp, term: str, retmax: int, email: str = "") -> list[str]:
    _, body = http.get(
        f"{EUTILS}/esearch.fcgi",
        _eutils_params({"db": "pubmed", "term": term, "retmax": retmax, "retmode": "json", "sort": "relevance"}, email),
    )
    try:
        return list(json.loads(body)["esearchresult"]["idlist"])
    except (ValueError, KeyError, TypeError) as exc:
        raise ProviderError("PubMed esearch returned an unexpected body", retryable=True) from exc


def pubmed_fetch(http: CachedHttp, pmids: list[str], subject: str, email: str = "") -> list[Source]:
    if not pmids:
        return []
    _, body = http.get(
        f"{EUTILS}/efetch.fcgi",
        _eutils_params({"db": "pubmed", "id": ",".join(pmids), "rettype": "abstract", "retmode": "xml"}, email),
    )
    by_id = {s.id: s for s in parse_efetch(body, subject)}
    return [by_id[f"PMID:{p}"] for p in pmids if f"PMID:{p}" in by_id]


_GREEK = {"α": "alpha", "β": "beta", "γ": "gamma", "δ": "delta", "κ": "kappa", "μ": "mu", "ω": "omega"}


def clean_name(name: str) -> str:
    """Strip query syntax from a model-supplied name. '/' separates words ("GIP/GLP-1"); Greek letters are spelled
    out and anything else non-ASCII dropped, because openFDA rejects non-ASCII queries ("Thymosin β4")."""
    for letter, spelled in _GREEK.items():
        name = name.replace(letter, f" {spelled}").replace(letter.upper(), f" {spelled}")
    name = name.encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", re.sub(r"[^\w .+-]", " ", name)).strip()


def searchable(names: list[str]) -> list[str]:
    """Cleaned, de-duplicated names usable as search terms. Chemical (IUPAC) names come back from the entity agent
    as synonyms; ClinicalTrials.gov rejects them ("Too complicated query") and they match nothing anywhere."""
    out = [clean_name(n) for n in names]
    return [n for n in dict.fromkeys(out) if n and len(n) <= MAX_NAME_CHARS and len(n.split()) <= 4]


def _quoted(names: list[str]) -> str:
    return "(" + " OR ".join(f'"{n}"' for n in searchable(names)) + ")"


def pubmed_queries(names: list[str], focus_terms: list[str]) -> list[tuple[str, int]]:
    """Queries for one subject, as (term, retmax): topic focus, human trials, general, anti-doping status."""
    base = _quoted(names)
    queries = []
    if focus_terms:
        queries.append((f"{base} AND {_quoted(focus_terms)}", 5))
    queries += [
        (f"{base} AND (randomized controlled trial[pt] OR clinical trial[pt] OR meta-analysis[pt])", 4),
        (base, 4),
        (f'{base} AND (doping OR WADA OR "anti-doping")', 2),
    ]
    return queries


# ---------- ClinicalTrials.gov ----------


def _phase_name(phase: str) -> str:
    """ClinicalTrials.gov phase codes ("PHASE1", "EARLY_PHASE1", "NA") as words."""
    m = re.fullmatch(r"(EARLY_)?PHASE(\d)", phase)
    if not m:
        return "not applicable" if phase == "NA" else phase
    return f"{'Early ' if m.group(1) else ''}Phase {m.group(2)}"


def parse_trials(body: str, subject: str) -> list[Source]:
    try:
        studies = json.loads(body).get("studies", [])
    except ValueError as exc:
        raise ProviderError("ClinicalTrials.gov returned invalid JSON", retryable=True) from exc
    out = []
    for st in studies:
        ps = st.get("protocolSection", {})
        ident, status = ps.get("identificationModule", {}), ps.get("statusModule", {})
        nct = ident.get("nctId")
        if not nct:
            continue
        design = ps.get("designModule", {})
        # "PHASE1" -> "Phase 1": a claim quoting the phase must find its number in the excerpt.
        phases = ", ".join(_phase_name(p) for p in design.get("phases") or []) or "not applicable"
        conditions = ", ".join((ps.get("conditionsModule", {}).get("conditions") or [])[:4])
        summary = ps.get("descriptionModule", {}).get("briefSummary", "")
        start = (status.get("startDateStruct") or {}).get("date", "")
        results = "yes" if st.get("hasResults") else "no"
        excerpt = (
            f"Registered trial. Status: {status.get('overallStatus', 'UNKNOWN')}. "
            f"Type: {design.get('studyType', '?')}. Phase: {phases}. Conditions: {conditions or '?'}. "
            f"Results posted: {results}. Summary: {summary}"
        )
        out.append(
            Source(
                id=nct,
                kind="trial",
                subject=subject,
                title=ident.get("briefTitle", nct),
                year=int(start[:4]) if start[:4].isdigit() else None,
                url=f"https://clinicaltrials.gov/study/{nct}",
                evidence_level="trial_registration",
                level_basis="registry",
                excerpt=re.sub(r"\s+", " ", excerpt)[:EXCERPT_CHARS],
            )
        )
    return out


def clinical_trials(http: CachedHttp, names: list[str], subject: str, page_size: int = 4) -> list[Source]:
    term = " OR ".join(f'"{n}"' for n in searchable(names))
    params = {"query.intr": term, "pageSize": page_size, "format": "json", "countTotal": "false", "fields": CT_FIELDS}
    _, body = http.get(CTGOV, params)
    return parse_trials(body, subject)


# ---------- openFDA ----------


_FDA_FIELDS = ("openfda.generic_name", "openfda.brand_name")
# Many Drugs@FDA records (e.g. Wegovy) carry no `openfda` block, so the product fields are searched too.
_DRUGSFDA_FIELDS = (*_FDA_FIELDS, "products.brand_name", "products.active_ingredients.name")


def _fda_search(names: list[str], fields: tuple[str, ...]) -> str:
    terms = [
        f'{field}:"{n}"' for n in dict.fromkeys(clean_name(n).replace("+", " ") for n in names) if n for field in fields
    ]
    return " ".join(terms)  # space = OR in openFDA query syntax


def _record_names(record: dict) -> set[str]:
    openfda = record.get("openfda", {})
    found = {v for key in ("generic_name", "brand_name") for v in openfda.get(key, [])}
    for p in record.get("products", []):
        found.add(p.get("brand_name", ""))
        found.update(a.get("name", "") for a in p.get("active_ingredients", []))
    return {f.lower() for f in found if f}


def _matches(record: dict, names: list[str]) -> bool:
    """True if a record names the subject as a whole word (openFDA phrase search also matches looser forms)."""
    found = _record_names(record)
    return any(re.search(rf"(?<![\w-]){re.escape(n.lower())}(?![\w-])", f) for n in names for f in found)


def _brand(name: str) -> str:
    """'MOUNJARO KWIKPEN' / 'WEGOVY (AUTOINJECTOR)' -> 'Mounjaro' / 'Wegovy': device variants share one brand."""
    return re.sub(r"\s*\(.*?\)", "", name).split()[0].title() if name.strip() else ""


class FdaFinding(BaseModel):
    approved: bool
    brands: list[str]
    sources: list[Source]


def fda_status(http: CachedHttp, names: list[str], subject: str) -> FdaFinding:
    """Approval status for a substance name from openFDA. A 404 from openFDA means no match."""
    search = _fda_search(names, _DRUGSFDA_FIELDS)
    status, body = http.get(f"{OPENFDA}/drugsfda.json", {"search": search, "limit": 20}, frozenset({200, 404}))
    approvals: list[Source] = []
    brands: set[str] = set()
    if status == 200:
        for app in json.loads(body).get("results", []):
            if not _matches(app, names):
                continue
            orig_ap = [
                s
                for s in app.get("submissions", [])
                if s.get("submission_type") == "ORIG" and s.get("submission_status") == "AP"
            ]
            if not orig_ap:
                continue
            number = app.get("application_number", "")
            products = app.get("products", [])
            app_brands = sorted({_brand(p.get("brand_name", "")) for p in products if p.get("brand_name")})
            brands.update(app_brands)
            date = orig_ap[0].get("submission_status_date", "")
            statuses = sorted({p.get("marketing_status", "") for p in products if p.get("marketing_status")})
            approvals.append(
                Source(
                    id=f"FDA:{number}",
                    kind="fda_approval",
                    subject=subject,
                    title=f"FDA application {number} ({', '.join(app_brands) or 'no brand'})",
                    year=int(date[:4]) if date[:4].isdigit() else None,
                    url=f"https://www.accessdata.fda.gov/scripts/cder/daf/index.cfm?event=overview.process&ApplNo={number.lstrip('ANDBL')}",
                    evidence_level="regulatory",
                    level_basis="regulator",
                    excerpt=(
                        f"FDA approved application {number}, sponsor {app.get('sponsor_name', '?')}, original approval "
                        f"{date or '?'}. Brand names: {', '.join(app_brands) or '?'}. "
                        f"Marketing status: {', '.join(statuses) or '?'}."
                    ),
                )
            )
    labels: list[Source] = []
    if approvals:
        lsearch = _fda_search(names, _FDA_FIELDS)
        lstatus, lbody = http.get(f"{OPENFDA}/label.json", {"search": lsearch, "limit": 8}, frozenset({200, 404}))
        if lstatus == 200:
            for lab in json.loads(lbody).get("results", []):
                openfda = lab.get("openfda", {})
                if not _matches(lab, names) or not lab.get("indications_and_usage"):
                    continue
                set_id, effective = lab.get("set_id", ""), lab.get("effective_time", "")[:4]
                brand = ", ".join(dict.fromkeys(_brand(b) for b in openfda.get("brand_name", []))) or subject
                if any(existing.title == f"FDA drug label: {brand}" for existing in labels):
                    continue  # repackager copies of the same label add nothing
                labels.append(
                    Source(
                        id=f"FDA-LABEL:{set_id}",
                        kind="fda_label",
                        subject=subject,
                        title=f"FDA drug label: {brand}",
                        year=int(effective) if effective.isdigit() else None,
                        url=f"https://dailymed.nlm.nih.gov/dailymed/lookup.cfm?setid={set_id}",
                        evidence_level="regulatory",
                        level_basis="regulator",
                        excerpt=f"{brand} indications and usage: "
                        + re.sub(r"\s+", " ", " ".join(lab["indications_and_usage"]))[:EXCERPT_CHARS],
                    )
                )
    if approvals:
        return FdaFinding(approved=True, brands=sorted(brands), sources=approvals + labels)
    none_found = Source(
        id=f"FDA-SEARCH:{re.sub(r'[^A-Za-z0-9-]', '', subject) or 'subject'}",
        kind="fda_search",
        subject=subject,
        title=f"openFDA search for {subject}: no FDA approval found",
        url="https://api.fda.gov/drug/drugsfda.json?search=" + search.replace(" ", "+"),
        evidence_level="regulatory",
        level_basis="regulator",
        excerpt=f"openFDA Drugs@FDA returned no approved application for: {', '.join(names)}.",
    )
    return FdaFinding(approved=False, brands=[], sources=[none_found])
