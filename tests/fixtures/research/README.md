# Recorded research fixtures

Real HTTP exchanges captured with `scripts/research_live.py TOPIC OUT --record DIR` on 2026-10-24
(PubMed E-utilities, ClinicalTrials.gov v2, openFDA, OpenRouter `z-ai/glm-5.3`).

- `bpc157/` — "BPC-157 benefits for healing injuries": unapproved peptide (openFDA 404 path).
- `sema/` — "Semaglutide vs tirzepatide for weight loss": two approved drugs, labels, two subjects. The live run
  was blocked by two rule bugs since fixed (negative numbers, "stack up"); replayed with the fixed rules the
  first attempt passes, so only its first four OpenRouter responses are consumed.

Bodies are trimmed to the fields `video_studio.research.sources` reads (author lists, references, label text
other than indications, full trial protocols removed). OpenRouter entries keep the response body plus the model
and the start of the system prompt used to route replays; no request headers are stored, so no API key.
