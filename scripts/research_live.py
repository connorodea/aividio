"""Run the research stage live for one topic and optionally record every HTTP exchange as test fixtures.

Usage: uv run python scripts/research_live.py "TOPIC" OUT_DIR [--record FIXTURE_DIR]
Writes research.json and verification.json to OUT_DIR. Needs VS_OPENROUTER_API_KEY; makes live calls.
Recorded OpenRouter requests keep only the response body: the Authorization header is never written.
"""

import argparse
import hashlib
import json
import sys
from pathlib import Path

import httpx

from video_studio.config import Settings
from video_studio.research import GuardrailBlocked, Researcher, from_settings
from video_studio.research.http import USER_AGENT

_FDA_KEEP = (
    "application_number",
    "sponsor_name",
    "submissions",
    "products",
    "openfda",
    "set_id",
    "effective_time",
    "indications_and_usage",
)


def _trim(url: str, text: str) -> str:
    """openFDA and efetch bodies are mostly fields sources.py never reads; keep fixtures small."""
    if "efetch.fcgi" in url:
        import xml.etree.ElementTree as ET  # noqa: S405 - our own recorded NCBI response

        root = ET.fromstring(text)  # noqa: S314
        for art in root.iter("PubmedArticle"):
            for drop in ("PubmedData",):
                for el in art.findall(drop):
                    art.remove(el)
            for parent in art.iter():
                for child in list(parent):
                    if child.tag in (
                        "AuthorList",
                        "GrantList",
                        "ChemicalList",
                        "KeywordList",
                        "CommentsCorrectionsList",
                    ):
                        parent.remove(child)
        return ET.tostring(root, encoding="unicode")
    if "clinicaltrials.gov" in url:
        body = json.loads(text)
        keep = {
            "identificationModule": ("nctId", "briefTitle"),
            "statusModule": ("overallStatus", "startDateStruct"),
            "designModule": ("studyType", "phases"),
            "conditionsModule": ("conditions",),
            "descriptionModule": ("briefSummary",),
        }
        for st in body.get("studies", []):
            ps = st.get("protocolSection", {})
            st["protocolSection"] = {
                m: {k: ps[m][k] for k in ks if k in ps.get(m, {})} for m, ks in keep.items() if m in ps
            }
            for k in list(st):
                if k not in ("protocolSection", "hasResults"):
                    del st[k]
        return json.dumps(body)
    if "api.fda.gov" not in url:
        return text
    try:
        body = json.loads(text)
    except ValueError:
        return text
    for r in body.get("results", []):
        for k in list(r):
            if k not in _FDA_KEEP:
                del r[k]
        if "openfda" in r:
            r["openfda"] = {k: v for k, v in r["openfda"].items() if k in ("generic_name", "brand_name")}
        for sub in r.get("submissions", []):
            sub.pop("application_docs", None)
    return json.dumps(body)


def recorder(fixture_dir: Path):
    fixture_dir.mkdir(parents=True, exist_ok=True)
    counter = {"n": 0}

    def save(response: httpx.Response) -> None:
        response.read()
        req = response.request
        counter["n"] += 1
        entry = {"method": req.method, "url": str(req.url.copy_with(query=None)), "status": response.status_code}
        if req.method == "GET":
            entry["params"] = dict(req.url.params)
        else:
            entry["request_json"] = json.loads(req.content)
        entry["body"] = _trim(str(req.url), response.text)
        digest = hashlib.sha256(str(req.url).encode() + req.content).hexdigest()[:10]
        (fixture_dir / f"{counter['n']:03d}_{req.url.host.split('.')[0]}_{digest}.json").write_text(
            json.dumps(entry, indent=1)
        )

    return [save]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("topic")
    ap.add_argument("out")
    ap.add_argument("--record")
    args = ap.parse_args()
    settings = Settings(script_provider="openrouter", research="on")
    researcher = from_settings(settings)
    assert isinstance(researcher, Researcher)
    if args.record:
        hooks = {"response": recorder(Path(args.record))}
        researcher.http._client = httpx.Client(headers={"User-Agent": USER_AGENT}, event_hooks=hooks)
        researcher.chat._client = httpx.Client(event_hooks=hooks)
        researcher.http._cache_dir = None  # record real responses, not cache hits
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    budget = researcher.budget()
    decision = researcher.decide(args.topic, budget)
    print("decision:", decision.active, decision.reason, decision.entities.model_dump() if decision.entities else None)
    if not decision.active:
        return 0
    sheet = researcher.fact_sheet(args.topic, decision.entities, budget)
    (out / "research.json").write_text(sheet.model_dump_json(indent=2))
    for c in sheet.claims:
        print(f"{c.id} [{c.evidence_level}] {c.text} {c.sources}")
    print("dropped:", json.dumps(sheet.dropped_claims, indent=1))
    try:
        result = researcher.script(args.topic, sheet, budget)
        report = result.report
    except GuardrailBlocked as exc:
        report = exc.report
        print("BLOCKED:", exc)
    (out / "verification.json").write_text(json.dumps({**report, "usage": budget.report()}, indent=2))
    for a in report["attempts"]:
        print(f"-- attempt {a['attempt']} coverage {a['coverage']} violations {a['violations']}")
        for r in a["sentences"]:
            print(f"   [{r['action']}/{r['verdict']}] {r['final_text'] or r['text']} {r['claims']}")
    print(f"cost ${budget.spent_usd:.4f}, {len(budget.usage)} llm calls, {researcher.http.requests} http requests")
    return 0


if __name__ == "__main__":
    sys.exit(main())
