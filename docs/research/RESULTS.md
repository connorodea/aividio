# Results: peptide videos with research guardrails (2026-10-24)

Same five topics as docs/research/BASELINE.md, rendered end to end with `VS_RESEARCH=on`, live OpenRouter
(`z-ai/glm-5.3` for every agent), live PubMed / ClinicalTrials.gov / openFDA, espeak narration and procedural
visuals. MP4s, fact sheets (`research.json`), verifier reports (`verification.json`), `captions.srt` and
`description.txt` are in `/Volumes/ToshibaODEA/agent-runs/research-guardrails/samples/0N/` (not in git). An
earlier run on intermediate code is kept in `samples/run1/`.

## Summary

| # | Topic | ffprobe (video, audio, duration) | Verifier | Claims / sources | FDA status (computed) | OpenRouter cost |
|---|---|---|---|---|---|---|
| 1 | BPC-157 benefits for healing injuries | h264 1080x1920, aac, 67.5 s | pass, 1 attempt, 8/8 kept | 16 / 11 | not approved | $0.1254 |
| 2 | TB-500 vs BPC-157 for injury recovery | h264 1080x1920, aac, 61.1 s | pass, 1 attempt, 8/8 kept | 18 / 15 | both not approved | $0.0033 |
| 3 | Semaglutide vs tirzepatide for weight loss | h264 1080x1920, aac, 68.6 s | pass, 1 attempt, 8/8 kept | 13 / 16 | approved: Ozempic, Rybelsus, Wegovy / Mounjaro, Zepbound | $0.0169 |
| 4 | GHK-Cu copper peptide for skin and hair | h264 1080x1920, aac, 65.2 s | pass, 1 attempt, 8/8 kept | 17 / 8 | not approved | $0.0374 |
| 5 | CJC-1295 and ipamorelin stack explained | h264 1080x1920, aac, 66.6 s | pass, 1 attempt, 8/8 kept | 15 / 9 | both not approved | $0.0088 |

Total OpenRouter spend for the five final videos: $0.19 (range $0.003–$0.125; the expensive runs are long
reasoning traces in the synthesis step, 32k completion tokens for BPC-157). Cap per job: $0.50. Research +
script wall time 10–160 s per video; whole render 67–219 s. Every video shows the disclaimer banner for 4 s and
ends with a 4 s sources card; every `captions.srt` ends with the disclaimer + sources cue.

Claims removed by the deterministic filter before the writer saw them: 1 (BPC-157: "cured"), 2 (TB-500: dose,
dosing), 6 (semaglutide: "subcutaneous", "once-weekly", "15 mg", "2.4 mg"), 0 (GHK-Cu), 2 (CJC-1295: dose,
protocols).

## Per topic, against the baseline

### 1. BPC-157
- Baseline: "discovered in stomach acid", vessel growth stated without saying it was in animals, "less downtime
  after injuries" extrapolated to people, no sources.
- Now: "a peptide isolated from human gastric juice" (PMID 40005999); healing effects "in small rodent models";
  the VEGFR2 / blood-vessel mechanism "in animal models"; a registered phase 2 hamstring trial with no results
  (NCT); "human data are extremely limited, and its efficacy has yet to be confirmed in people"; "The FDA has not
  approved BPC-157 for any medical use" (openFDA).

### 2. TB-500 vs BPC-157
- Baseline: invented comparative claims ("TB-500 spreads through your entire system"), stacking promoted,
  "before injecting anything", TB-500 status missing.
- Now: both stated as not FDA-approved; a cell study and a rat Achilles-tendon study labelled as such; reviews:
  "most studies used small rodents, and human effectiveness is unconfirmed"; no stacking, no injection wording.
- In `run1`, the entity agent used thymosin β4 (the parent protein) as a TB-500 synonym, and a thymosin β4
  eye-drop trial reached the script. Fixed: synonyms must be the same molecule. The final run cites no
  thymosin β4 result.

### 3. Semaglutide vs tirzepatide
- Baseline: "two weight loss injections" sold as Ozempic/Wegovy/Mounjaro/Zepbound (mixes diabetes and weight
  brands), "around fifteen" / "closer to twenty percent" with no trial.
- Now: brands from openFDA, including Wegovy (missing until product-level search was added); head-to-head trial
  "751 adults with obesity but without diabetes … 20.2% … at week 72, versus 13.7%" (PMID 40353578);
  waist circumference 18.4 vs 13.0 cm; GI adverse events 1.59 times more likely (meta-analysis); Wegovy and
  Zepbound label indications for long-term weight reduction (FDA labels). No doses: the filter removed every
  "2.4 mg", "15 mg" and "once-weekly" claim.

### 4. GHK-Cu
- Baseline: "only recently unlocked" (wrong), dermatologists pairing it with retinol (invented), vitamin C advice,
  product tips, no regulatory status.
- Now: not an FDA-approved drug; collagen/elastin effects attributed to reviews; a 2025 review found evidence on
  permeability and effectiveness "still insufficient"; a 13-patient randomized trial where GHK-Cu "didn't
  outperform the control"; a registered phase 2 wound-gel trial without results. No product or usage advice.

### 5. CJC-1295 + ipamorelin
- Baseline: "Typical protocols involve injecting ipamorelin before bed and dosing CJC-1295 once or twice a week"
  and "not FDA approved for these uses" (implies other approved uses).
- Now: "not an FDA-approved drug: the FDA has not approved it for any medical use" for each; human
  pharmacology from the 2006 trials (half-life 5.8–8.1 days, mean GH +46%); ipamorelin effects "mostly shown in
  animal and cell studies". The words stack/protocol/dose do not appear. "A single injection" appears only as
  the study's method, not as an instruction.

## What the evidence runs caught in the guardrails themselves (all fixed, with tests)

| Found in | Problem | Effect | Fix |
|---|---|---|---|
| live semaglutide run | openFDA records without an `openfda` block (Wegovy) were not found | brand list incomplete | search product brand and ingredient fields |
| live semaglutide run | "-20.2%" lost its number; "stack up" matched the protocol rule | correct script blocked | number regex, `stack(?! up)` |
| sample 2 | openFDA rejects non-ASCII ("Thymosin β4") with HTTP 400 | job failed | Greek letters spelled out, ASCII only |
| sample 5 | "5.8-8.1 days", "aged 20-40" lost their numbers | correct script blocked | ranges keep numbers |
| sample 5 | a WADA statement cited to an in-vitro lab paper was prefixed "In laboratory cell studies" and then needed a cell label | correct script blocked | legal/regulatory statements are `context` claims |
| sample 2 | "just 3 studies" vs a claim saying "three" | one paid rewrite | spelled-out numbers in claims count |
| run1 | scripts ran 75–93 s | over the 45–75 s target | 160-word cap; now 61–69 s |
| review | a plan-length cut could drop the regulatory sentence | could ship without it | sources card time is reserved; such a cut fails the job |

Each false positive failed closed (job blocked, nothing shipped), which is the intended direction.

## Residual risks (need a decision or follow-up)

1. **WADA status of BPC-157 is unresolved.** A 2025 review (PMID 40005999) says BPC-157 "is not currently
   listed as banned by WADA". The fact sheets for samples 1 and 2 still contain that claim (they were built
   before the filter); neither script used it. Claims of that kind are now dropped. There is no WADA source the
   pipeline can read (wada-ama.org blocks automated access), so WADA status appears only when a fetched paper
   states a prohibition.
2. **Sources can be wrong.** The pipeline is faithful to the abstracts it fetched, not to the truth. A wrong
   abstract is repeated with a citation.
3. **Rules are English regexes.** A dosing or advice paraphrase they do not know, which the verifier also
   misses, can ship. Extend `research/rules.py` from real rejects.
4. **Sign of a change.** Sample 3 says "a 20.2% weight change" where the claim says -20.2%: direction is implied
   by context, not stated.
5. **Auto-prefix wording.** A definitional claim sourced only from animal papers gets "In animal studies, …"
   even when the fact is not about animals (seen in run1 sample 5).
6. **Cost variance.** GLM-5.3 sometimes produces very long reasoning in synthesis ($0.13 vs $0.003).
