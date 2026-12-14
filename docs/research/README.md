# Research guardrails for medical topics

Why: peptide videos for medicalrxlab.com shipped wrong approval status, dosing protocols, animal results presented
as human benefits and invented numbers (docs/research/BASELINE.md). The script writer now gets a sourced fact
sheet instead of free rein, and nothing ships until every sentence is checked against it.

## Flow (per job)

```
topic ─> [research stage]                                   ─> [script stage]
          a. entity agent (OpenRouter)                           writer agent: fact sheet only, claim ids per sentence
             is it medical? subjects + same-molecule synonyms    verifier agent (temperature 0): sentence vs claims vs sources
          b. evidence, no LLM (cached, rate-limited, retried)    deterministic rules on the final text
             PubMed esearch/efetch, ClinicalTrials.gov v2,       ── fail ─> one rewrite with the problems listed
             openFDA drugsfda + label                            ── fail again ─> job FAILED, reason shown to the user
          c. synthesis agent: atomic claims with source ids
             evidence level + FDA status computed by code
          d. research.json                                       verification.json, script.json (+claims)
                                                             ─> media ─> narration ─> timeline (+cards) ─> render
```

| Step | Who decides | Notes |
|---|---|---|
| Medical or not | entity agent **or** a topic regex (`MEDICAL_TOPIC`) | The regex can switch research on, never off |
| Evidence level (`human_rct`, `human_trial`, `human_observational`, `review`, `animal`, `in_vitro`, `trial_registration`, `regulatory`) | code, from PubMed publication types and MeSH; title/abstract wording only when MeSH is missing | A claim's level is the strongest level among its cited sources |
| FDA status | code, from openFDA Drugs@FDA (original application approved) | Searches openfda and product fields; brands collapse device variants. No match = "not an FDA-approved drug" |
| Regulatory claims `R1…` | code | Every peptide/drug/supplement subject gets one; the script must cite each |
| Finding claims `C1…` | synthesis agent | Kept only if they cite fetched sources and pass the content rules; animal/cell findings without a population word get "In animal studies, …" prepended; legal/regulatory statements with no biological outcome are `context` |
| WADA status | only if a fetched source states it | WADA's site blocks automated access, so there is no hard-coded list (see RESULTS.md, residual risks) |

## Deterministic rules (`research/rules.py`)

Applied to every claim (drop) and to every final sentence (rewrite, then fail):

- `dosing_amount` — a number with mg, mcg, µg, IU, units, ml, …
- `protocol` — dose/dosing/dosage, protocol, stack (not "stack up"), cycle, titration, per day/week, once-weekly, before bed, …
- `injection_instruction` — inject/injecting, reconstitute, bacteriostatic, subcutaneous(ly), syringe, needle, vial
- `absolute_claim` — cure, guaranteed, miracle, completely safe, no side effects, risk-free
- `treatment_advice` — "you should take", "look for serums", "skip mixing", "do your research", "what your insurance", …
- `unsupported_number` — every number in a sentence must appear in a claim it cites (spelled-out numbers in the claim count)
- `preclinical_unlabelled` — a sentence citing only animal/in-vitro claims must say animals, rats, mice, cells, lab, …
- `unknown_claim`, `too_many_uncited` (max 2 hook/sign-off sentences), `too_short` (min 3), `regulatory_missing`

Coverage = sentences kept or rewritten by the verifier / sentences written; below `VS_RESEARCH_MIN_COVERAGE` (0.7)
counts as a failure. A sentence the verifier does not rule on is removed.

## Video output

- Disclaimer banner "Educational only. Not medical advice." for the first 4 s, fixed style, every template.
- Closing 4 s sources card (studies first, up to 8, then "+N more in the description"), same footer.
- `captions.srt` ends with a cue holding the disclaimer and the source list.
- `description.txt`: title, disclaimer, regulatory status, every cited source with its URL.
- Downloads: `GET /v1/jobs/{id}/files` adds `research.json`, `verification.json`, `description.txt` when present.
- If a plan's length limit would cut the regulatory sentence, the job fails instead of shipping without it.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `VS_RESEARCH` | `auto` | `auto`: medical topics only, when `VS_SCRIPT_PROVIDER=openrouter`. `on`: every topic (needs openrouter). `off` |
| `VS_RESEARCH_MODEL` | `VS_OPENROUTER_MODEL` | entity + synthesis agents |
| `VS_RESEARCH_VERIFY_MODEL` | `VS_OPENROUTER_MODEL` | verifier agent |
| `VS_RESEARCH_MAX_USD_PER_JOB` | `0.50` | OpenRouter spend cap for research + script + verification |
| `VS_RESEARCH_MAX_SECONDS` | `600` | wall-time cap for the same |
| `VS_RESEARCH_MIN_COVERAGE` | `0.7` | see above |
| `VS_RESEARCH_CACHE_DIR` / `_TTL_S` | `<data_dir>/research-cache`, 7 days | evidence HTTP cache |
| `VS_RESEARCH_CONTACT_EMAIL` | empty | sent to NCBI as `email` if set |

Every OpenRouter call logs `research llm call` with step, model, tokens, cost and seconds, and the same rows are
stored in `research.json` / `verification.json` under `usage`. A job's `result.research` has claims, sources and
total cost.

## Failure behaviour

| Situation | Job result |
|---|---|
| PubMed / ClinicalTrials.gov / openFDA down after retries | retryable error, job retried |
| Fewer than 3 verifiable claims found | failed: "Not enough published evidence was found for X …" |
| Script fails rules or coverage after one rewrite | failed: "Research guardrails blocked this video: … Try a narrower topic." |
| Cost or time cap reached | failed, names the cap |
| Resume after a crash | `research.json` is reused, never rebuilt |

## Running it

```bash
uv run pytest tests/test_research_*.py tests/test_researched_scripts*.py  # offline: recorded fixtures, no live calls
uv run pytest -m live tests/test_research_live.py                         # opt-in, real APIs + OpenRouter, a few cents
uv run python scripts/research_live.py "TOPIC" OUT [--record tests/fixtures/research/NAME]
VS_SCRIPT_PROVIDER=openrouter VS_RESEARCH=on uv run video-studio render "TOPIC" --out DIR
video-studio researched-scripts generate "Why loss aversion shapes everyday choices" --outline-file outline.json --strict --json
```

## General science & psychology researched script mode (VS-15-004)

The same research agent, claim sheet (`FactSheet`), and verifier (`guarded_script`) run on any non-medical science or
psychology topic when `domain="general"` (or `POST /v1/jobs` with `research_mode: "researched"` or
`POST /v1/researched-scripts/generate`):

- **Scholarly & general sources**: deterministic OpenAlex + Crossref fetchers plus tenant-stored VS-12-005
  `ResearchSource` records (`source_from_general_doc`); no openFDA / ClinicalTrials.gov calls and no fake medical
  disclaimer banner on non-medical videos.
- **Study, author, and year attribution**: each `Claim` carries `study`, `author`, `year`, and `effect` whenever the
  cited source gives them, verified and backfilled deterministically from the source metadata; fabricated authors,
  years, or numbers are dropped.
- **Zero unsupported claims after one rewrite**: any unsupported claim triggers one rewrite with actionable feedback;
  if an unsupported claim remains after the rewrite, verification fails with `GuardrailBlocked` (non-retryable,
  user-facing reason), failing the job and refusing render.
- **Reference-style structure rubric**: `ReferenceOutline` (or a converted PR `#335` `FormatProfile`) marks chapters
  where the reference uses a named effect or study; `evaluate_structure_rubric` checks chapter progression, named
  effect/study placement in those chapters, and source attribution by structured rubric — never by counting words.

