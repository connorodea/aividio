# Cost-per-Video Model & Hosting Price Proposal (VS-10-002)

**Date:** 2026-12-13 (live measurements collected 2026-12-14 UTC)  
**Status:** **PROPOSAL — AWAITING OWNER APPROVAL.** Nothing has been created or modified in Polar or Stripe.  
**Evidence sources:**
- Live agent & provider ledger run: [`docs/evidence/vs-13-006/README.md`](../evidence/vs-13-006/README.md) (`conversation_id=dfbb0b4d-63b7-41b9-ac2a-d45532252bd8`, total real spend `$0.103417`)
- Public OpenRouter pricing catalog fetched live 2026-12-14 (`anthropic/claude-haiku-5.5`, `anthropic/claude-sonnet-5.5`, `anthropic/claude-opus-5.5`, `google/gemini-3.8-flash`, `z-ai/glm-5.3`)
- Replicate & fal.ai configured unit prices (`src/video_studio/providers/replicate.py`, `src/video_studio/config.py`)
- Render worker CPU benchmarks (`docs/OPERATIONS.md:295–325`, `docs/STATUS-2026-10-23.md:34`)
- Competitive positioning (`docs/competitive/POSITIONING.md`, `SUBMAGIC.md`, `REVID.md`)

---

## 1. Measured Unit Costs (Live Ledger + Provider Catalog)

| Cost Component | Measured / Quoted Rate | Basis / Source |
|---|---:|---|
| **Agent Turn — Haiku 5.5 (OpenRouter `/api/v1/messages`)** | **$0.0108 / turn** | Measured Turn 4 ledger `$0.008349` × `1.293` OpenRouter `/api/v1/key` reconciliation factor (`+$0.011698` observed across 16 agent calls) |
| **Agent Turn — Sonnet 5.5 (cached prompt)** | **$0.0450 / turn** | Live OpenRouter catalog (`$2.00/$10.00` per Mtok; ~10k in, 1.5k out, 27k cache read) |
| **Metadata LLM (Haiku 5.5)** | **$0.00036 / video** | Measured Job 4 `metadata.json` (421 in / 643 out, 3.61 s) |
| **Director LLM — Haiku 5.5 (12–16 calls)** | **$0.014 / attempt** | Measured Jobs 1–3 (`$0.0107`, `$0.0158`, `$0.0152`; 0/3 pass rate on Haiku) |
| **Director LLM — Sonnet 5.5 (writer + judge)** | **$0.140 / 60 s video** | Live OpenRouter catalog (`$2/$10` per Mtok; ~15k in + 12k out, scales with duration: 0.85× at 30 s, 1.6× at 3 min, 2.8× at 10 min) |
| **Vision QA — Gemini 3.8 Flash** | **$0.0018 / shot** | Live OpenRouter catalog (`$0.825/$4.125` per Mtok; ~1.2k in + 200 out per shot frame) |
| **Fish Audio TTS (`drama-3`)** | **$0.01130 / narration min** | **Measured live wallet delta** `$0.009840` for `52.233 s` (`589` chars, 8 lines) |
| **ElevenLabs Pro TTS (SOTA reference)** | **$0.150 / narration min** | Quoted benchmark (~1,000 chars/min on Scale/Pro tier) |
| **Pexels Stock Video** | **$0.000 / clip** | Free API tier (measured live: 7 clips, 24,962 monthly quota remaining) |
| **Replicate `flux-schnell` / `flux-dev` AI still** | **$0.003 / $0.025 / image** | Configured in `replicate.py` / `config.py` (Apache-2.0 / dev weights) |
| **Replicate `wan-2.2-i2v-fast` (480p, 5 s clip)** | **$0.050 / clip** | Configured in `replicate.py` (`$0.075/shot` combined with `flux-dev` still) |
| **SOTA Cinema 1080p i2v (Flux Pro + Kling 2.1 / Veo 3)** | **$0.300 / clip** | External SOTA upgrade benchmark (`$0.04` still + `$0.26` 5 s 1080p i2v) |
| **Local Whisper `base.en` alignment** | **$0.000 / min** | Runs on worker CPU (included in worker compute below) |

---

## 2. Infrastructure Cost per Rendered Video Minute

From `docs/STATUS-2026-10-23.md` and `docs/OPERATIONS.md:304–315`:
- **Production node (`HetznerVS` — Hetzner CAX21):** 4 ARM64 Ampere vCPU, 8 GB RAM, 80 GB NVMe = `€12.49/mo` + `€2.50/mo` backups = `€14.99/mo` (**`$16.20/mo`** at 1.08 USD/EUR).
- **Fully loaded node cost** (CAX21 + amortized Postgres/Redis/object storage/egress share): **`$25.00/mo`**.
- **Worker concurrency:** `2` concurrent render workers (`mem_limit: 3000m`) → `2 × 43,200 = 86,400 worker-minutes/month` theoretical capacity.
- **Measured render wall-time ratios (`docs/OPERATIONS.md`):**
  - CAX21 `1080p` 9:16 (`medium`): **4.0–7.0 min per 60 s video** (midpoint **5.5× RT**).
  - ARM64 resolution scaling ratios vs 1080p: `1080p = 1.00×`, `1440p (veryfast) = 0.82×`, `2160p (veryfast) = 1.72×`.
  - *(Reference: 10-core Apple Silicon ARM64 renders 1080p at `1.53× RT`, 1440p at `1.26× RT`, 2160p at `2.62× RT`; our live Job 5 1440p export ran at `4.30× RT` under heavy multi-agent host contention.)*

| Node Utilization | Cost Basis | Cost / Worker-Min | **1080p ($ / video-min)** | **1440p ($ / video-min)** | **2160p 4K ($ / video-min)** |
|---|---|---:|---:|---:|---:|
| **70% (High load)** | Pure CAX21 (`$16.20/mo`) | $0.00027 | $0.0015 | $0.0012 | $0.0025 |
| **70% (High load)** | Fully loaded (`$25.00/mo`) | $0.00041 | $0.0023 | $0.0019 | $0.0039 |
| **50% (Steady SaaS)** | Pure CAX21 (`$16.20/mo`) | $0.00038 | $0.0021 | $0.0017 | $0.0035 |
| **50% (Steady SaaS)** | Fully loaded (`$25.00/mo`) | $0.00058 | $0.0032 | $0.0026 | $0.0055 |
| **25% (Bursty SaaS — used in COGS below)** | Pure CAX21 (`$16.20/mo`) | $0.00075 | $0.0041 | $0.0034 | $0.0071 |
| **25% (Bursty SaaS — used in COGS below)** | **Fully loaded (`$25.00/mo`)** | **$0.00116** | **$0.0064** | **$0.0052** | **$0.0110** |

**Key takeaway:** CPU render infrastructure is **`$0.002–$0.011` per rendered video-minute** — less than 1% of COGS on AI-visual tiers. **Paid AI visual generation (`$0.025–$0.30/shot`) and Director LLMs (`$0.14–$0.60/video`) dominate unit economics**, not FFmpeg compute.

---

## 3. Cost-per-Video Table (All Tiers × All Durations)

All rows use **conservative 25%-utilization fully-loaded CAX21 infra** and include the **+29.3% OpenRouter agent reconciliation buffer**.

### Tier Definitions
- **Draft:** One-shot Haiku 5.5 + Fish Audio `drama-3` + 100% Pexels stock + Whisper alignment + 1080p.
- **Standard:** Haiku 5.5 Agent + Director Sonnet 5.5 + Gemini 3.8 Flash Vision QA + Fish Audio `drama-3` + **50% Pexels / 50% Replicate `flux-dev` AI stills** (`4 / 7 / 15 / 35` AI images across `30s / 60s / 3m / 10m`) + 1440p.
- **Best (Built-in Max i2v):** Sonnet 5.5 Agent + Director Sonnet 5.5 + Vision QA + Fish Audio `drama-3` + **100% Replicate `flux-dev` + `wan-2.2-i2v-fast`** (`10 / 18 / 36 / 80` animated clips @ `$0.075/shot`) + 4K (2160p).
- **SOTA Cinema (Upgrade Benchmark):** Same beat density as Best, upgraded to ElevenLabs Pro TTS (`$0.15/min`) + Flux Pro + Kling 2.1 / Veo 3 1080p i2v (`$0.30/shot`) + 4K.

| Tier | Duration | Agent LLM | Director / Script + Vision QA | TTS | Visuals | Infra (CAX21 25% util) | **Total COGS / Video** | **COGS / Video-Min** |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| **Draft** | **30 s** | $0.0108 | $0.0014 | $0.0057 | $0.0000 | $0.0032 | **$0.021** | $0.042 |
| **Draft** | **60 s** | $0.0108 | $0.0014 | $0.0113 | $0.0000 | $0.0064 | **$0.030** | $0.030 |
| **Draft** | **3 min** | $0.0108 | $0.0034 | $0.0339 | $0.0000 | $0.0191 | **$0.067** | $0.022 |
| **Draft** | **10 min** | $0.0108 | $0.0104 | $0.1130 | $0.0000 | $0.0637 | **$0.198** | $0.020 |
| **Standard** | **30 s** | $0.0108 | $0.1338 | $0.0057 | $0.1000 *(4 img)* | $0.0026 | **$0.253** | $0.506 |
| **Standard** | **60 s** | $0.0108 | $0.1656 | $0.0113 | $0.1750 *(7 img)* | $0.0052 | **$0.368** | $0.368 |
| **Standard** | **3 min** | $0.0108 | $0.2784 | $0.0339 | $0.3750 *(15 img)* | $0.0157 | **$0.714** | $0.238 |
| **Standard** | **10 min** | $0.0108 | $0.5184 | $0.1130 | $0.8750 *(35 img)* | $0.0522 | **$1.569** | $0.157 |
| **Best (Built-in i2v)** | **30 s** | $0.0450 | $0.1444 | $0.0057 | $0.7500 *(10 i2v)* | $0.0055 | **$0.951** | $1.901 |
| **Best (Built-in i2v)** | **60 s** | $0.0450 | $0.1868 | $0.0113 | $1.3500 *(18 i2v)* | $0.0109 | **$1.604** | $1.604 |
| **Best (Built-in i2v)** | **3 min** | $0.0450 | $0.3172 | $0.0339 | $2.7000 *(36 i2v)* | $0.0328 | **$3.129** | $1.043 |
| **Best (Built-in i2v)** | **10 min** | $0.0450 | $0.5924 | $0.1130 | $6.0000 *(80 i2v)* | $0.1095 | **$6.860** | $0.686 |
| *SOTA Cinema (Ref)* | *30 s* | *$0.0450* | *$0.1864* | *$0.0750* | *$3.0000 (10 clips)* | *$0.0055* | ***$3.312*** | *$6.624* |
| *SOTA Cinema (Ref)* | *60 s* | *$0.0450* | *$0.2428* | *$0.1500* | *$5.4000 (18 clips)* | *$0.0109* | ***$5.849*** | *$5.849* |
| *SOTA Cinema (Ref)* | *3 min* | *$0.0450* | *$0.4012* | *$0.4500* | *$10.8000 (36 clips)* | *$0.0328* | ***$11.729*** | *$3.910* |
| *SOTA Cinema (Ref)* | *10 min* | *$0.0450* | *$0.7044* | *$1.5000* | *$24.0000 (80 clips)* | *$0.1095* | ***$26.359*** | *$2.636* |

---

## 4. Why the Old Un-Modeled Prices in `POSITIONING.md` Would Lose Money

`docs/competitive/POSITIONING.md` previously proposed **Pro $29/mo (100 min with AI images)** and **Business $99/mo (1,000 min)** without a metered AI-spend allowance:
- If a **Pro ($29)** user renders 100 × 60 s Standard videos (`100 × $0.368 = $36.80` COGS + `$1.56` Polar fee = `$38.36`), gross margin is **`-32.3%` (net loss of -$9.36/user/mo)**.
- If a **Business ($99)** user renders 1,000 × 60 s Standard videos (`$368` COGS), gross margin is **`-276%` (-$273/user/mo)** — or **`-$1,500/user/mo`** on Best i2v!

**Architectural fix already built in the repo:** Pair **Render Minutes** (cheap CPU compute, `$0.006/min`) with a hard-enforced **Monthly AI Spend Allowance** via our existing unified spend cap (`VS_SPEND_CAP_MODE=enforce`, `VS_SPEND_CAP_<PLAN>_MONTHLY_USD` in `src/video_studio/config.py:185–188`), plus one-time **Top-Up Packs** when power users want extra AI-generated shots or SOTA Cinema i2v clips.

---

## 5. Price Proposal (Target Gross Margin >= 70% — Even at 100% Worst-Case Usage!)

### Pricing Formula (Derived Directly from COGS)
We require **net gross margin >= 70.0%** even under **100% worst-case quota exhaustion** AND even on **Annual (-20%)** billing, after **Polar Merchant-of-Record fees (`4.0% + $0.40` per transaction)** *(strictly more conservative than Stripe Billing's `~3.4% + $0.30`)* and a **5% blended safety buffer** on AI provider variance:

```text
Worst_COGS(plan) = Payment_Fee(price)
                 + (Included_Render_Minutes × Max_Res_Infra_Cost_Per_Min)
                 + (Included_AI_Allowance_USD × 1.05)

Gross_Margin     = (Price - Worst_COGS) / Price  >=  0.70

Solving for max safe AI allowance at target worst-case margin M (e.g. M = 0.70 on Annual = 0.80 × Price_mo):
  AI_Allowance_Max = ( (1 - M - 0.04) × Eff_Monthly_Price - Fee_Fixed_Mo - Worst_Infra ) / 1.05
```

### 5a. Hosted Subscription Plans (Proposed — Do NOT Create in Polar Yet)

| Plan | Monthly Price | Annual Price (-20%) | Render Mins / Mo | Max Res & Max Length | **Enforced AI Allowance (`VS_SPEND_CAP`)** | Approx. Monthly Video Output (60 s Shorts)* | Worst-Case COGS (Mo) | **Worst-Case GM (Mo / Ann)** | **Typical GM (55% min, 60% AI)** |
|---|---:|---:|---:|---|---:|---|---:|---:|---:|
| **Free** | **$0** | $0 | 5 min | 1080p, 60 s | **$0.10** *(offline Kokoro + Pexels + Haiku)* | 5 Draft (offline/stock) | $0.14 | Acquisition | Acquisition |
| **Creator** | **$29/mo** | **$278/yr** ($23.17/mo) | **60 min** | 1080p, 3 min | **$4.50** | Up to **60 Draft**, or **~12 Standard**, or **~2–3 Best i2v** | $6.67 | **77.0% / 73.8%** | **84.6% / 83.3%** |
| **Pro** | **$79/mo** | **$758/yr** ($63.17/mo) | **200 min** | 1440p (2K), 10 min | **$13.00** | Up to **200 Draft**, or **~35 Standard**, or **~8 Best i2v** | $18.25 | **76.9% / 72.7%** | **84.7% / 82.5%** |
| **Business** | **$199/mo** | **$1,910/yr** ($159.17/mo) | **600 min** | 2160p (4K), 30 min | **$32.00** | Up to **600 Draft**, or **~88 Standard**, or **~20 Best i2v** | $48.53 | **75.6% / 70.7%** | **85.1% / 82.6%** |

*\*Once a tenant hits their monthly AI allowance, Draft/stock/offline renders and BYOK/self-hosted jobs continue working up to their render-minute cap, or they buy an instant Top-Up Pack. In the UI, show friendly credits (e.g. `1 credit = $0.01` provider budget → Creator = `450` AI credits, Pro = `1,300` AI credits, Business = `3,200` AI credits) backed 1:1 by `agent_ledger`.*

### 5b. Optional One-Time Top-Up Packs (Roll-Over 12 Months)

Formula: `Price >= (Payment_Fee + Extra_Mins × $0.008 + AI_Allowance × 1.05) / 0.30` (guarantees `>= 70.0%` gross margin at 100% exhaustion):

| Pack | One-Time Price | Included AI Allowance (Credits) | Bonus Render Minutes | Approx. Extra Videos (60 s) | Worst-Case COGS (incl. Polar 4%+$0.40) | **Worst-Case GM** |
|---|---:|---:|---:|---|---:|---:|
| **Top-Up S (Starter)** | **$19** | **$4.00** *(400 credits)* | +30 min | ~11 Standard or ~2 Best i2v | $5.60 | **70.5%** |
| **Top-Up M (Studio)** | **$49** | **$11.00** *(1,100 credits)* | +90 min | ~30 Standard or ~6 Best i2v or ~2 SOTA Cinema | $14.63 | **70.1%** |
| **Top-Up L (Agency)** | **$129** | **$29.00** *(2,900 credits)* | +250 min | ~80 Standard or ~18 Best i2v or ~5 SOTA Cinema | $38.01 | **70.5%** |

### 5c. Self-Hosted Commercial License (Zero Variable COGS)
- **Self-Hosted Commercial License:** **$299/year per server** (unchanged from `POSITIONING.md`), unlimited render minutes, customer brings own provider keys (`BYOK`). Polar fee `$12.36` → **95.9% gross margin**.

### 5d. Competitive Positioning Check
- **vs Submagic** (Starter `$19`, Pro `$39`, Business `$69`): Submagic only captions uploaded talking-head clips (no script-to-video, no AI video generation, no API-first agent). Video Studio Creator (`$29`) includes full end-to-end script→voice→visuals→captions + API/CLI.
- **vs Revid.ai** (Hobby `$39`, Growth `$39`, Elite `$89`, Ultra `$199`, credit packs `$49–$1,900`): Video Studio undercuts Revid at entry (`$29` vs `$39`), matches agency tier (`$199` vs `$199`), adds **no API surcharge** (Revid adds +10 credits per API render), **full self-hosting option**, and **transparent ledger accounting**.

---

## 6. Pre-Launch Accounting Prerequisites & Owner Decision Checklist (VS-10-002)

Before creating live products/prices in Polar or Stripe:
1. **Fix the two accounting blind spots found in `VS-13-006`** so `VS_SPEND_CAP_MODE=enforce` captures 100% of variable provider spend:
   - Ledger Fish Audio TTS (`$0.0113/min`) and `metadata.json` LLM calls (`$0.00036/video`) into `agent_ledger`.
   - Reconcile OpenRouter `/api/v1/messages` agent calls (capture actual cost header or apply 1.15–1.30× OpenRouter multiplier / switch agent to direct Anthropic API key).
2. **Owner decisions needed from Connor to unblock `VS-10-002`:**
   - [ ] Approve the **3-tier plan table** (`Creator $29 / Pro $79 / Business $199`, Annual `-20%`) and AI credit caps (`$4.50 / $13.00 / $32.00`), OR request adjustments.
   - [ ] Approve the **3 Top-Up Packs** (`$19 / $49 / $129`) and **$299/yr Self-Hosted** license.
   - [ ] Confirm billing processor (**Polar MoR** vs **Stripe Billing**) before any live products/prices/webhooks are created.
   - [ ] Approve lifting the OpenRouter Haiku-only guardrail + funding Replicate/fal.ai so Standard & Best tiers can run live.
