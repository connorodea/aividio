# VS-13-006 Live Agent SOTA End-to-End Evidence

**Run window (UTC):** `2026-12-14T01:54:46Z` to `2026-12-14T02:36:45Z`  
**Branch:** `chore/live-agent-sota` (base `origin/main` `d6b49fb`)  
**Owner approval:** Connor O'Dea (2026-12-13) — live keys from `.env`, no spend cap (`tenant_cap_usd = null`).  
**Conversation ID:** `dfbb0b4d-63b7-41b9-ac2a-d45532252bd8` (`business` plan tenant `909f1deb-ac8b-4a32-9024-4aeeb2493227`, isolated Postgres DB `video_studio_live_sota` on `127.0.0.1:55432`, `VS_GATE_REMOTE=0`, no Modal).

## 1. Executive Summary & Provider Reconciliation

| Spend Category | Calls | Ledger Reserved (USD) | Ledger Settled / Recorded (USD) | Provider Usage API Actual (USD) | Variance | Reconciliation Status |
|---|---:|---:|---:|---:|---:|---|
| Agent (`entry_kind=agent`, OpenRouter `/api/v1/messages`, `anthropic/claude-haiku-5.5`) | 16 | $0.112679 | $0.039866 | *$0.051564 (implied from key delta)* | +$0.011698 (+29.3%) | **Reconciled via `/api/v1/key` — exposed billing gap** (see below) |
| Director LLM (`entry_kind=provider`, OpenRouter `/api/v1/chat/completions`, Jobs 1–3) | 43 | $1.710000 | $0.041674 | $0.041653 (`/api/v1/generation` sum) | -$0.000021 (-0.05%) | **Exact match** (all 43 `gen-*` IDs verified) |
| Metadata LLM (Job 4 `metadata.json`, OpenRouter `/api/v1/chat/completions`) | 1 | *unreserved* | $0.000360 (`metadata.json` only) | $0.000360 (included in key delta) | $0.000000 | **Recorded in artifact, missing from `agent_ledger`** |
| **OpenRouter Subtotal** | **60** | **$1.822679** | **$0.081900** | **$0.093577 (`/api/v1/key` delta)** | **+$0.011677 (+14.3%)** | **Verified zero external key activity post-run (`20.018817` idle)** |
| Fish Audio TTS (`drama-3`, voice `bf322df2096a46f18c579d0baa36f41d`, 52.233 s / 8 lines) | 8 | *unreserved* | *$0.000000 (not in ledger)* | $0.009840 (`/wallet/self/api-credit` delta) | +$0.009840 | **Reconciled via wallet API; missing from `agent_ledger`** |
| Replicate (`flux-dev` + `wan-2.2-i2v-fast`, Job 4) | 14 | $0.525000 | $0.000000 (14 released, 0 uncertain) | $0.000000 (`GET /v1/predictions`: 0 created) | $0.000000 | **Exact match** — HTTP 402 zero credit; all 14 released cleanly |
| Pexels Stock Video (7 HD fallback clips, Job 4) | 7 | $0.000000 | $0.000000 | $0.000000 (free tier, 24,962 quota left) | $0.000000 | **Exact match** |
| Whisper `base.en` local CPU word alignment (Job 4) | 1 | $0.000000 | $0.000000 | $0.000000 (local CPU) | $0.000000 | **Exact match** |
| **GRAND TOTAL (Entire 5-Turn, 5-Job Live Run)** | **90** | **$2.347679** | **$0.081900** | **$0.103417** | **+$0.021517** | **0 uncertain charges, 0 unresolved reservations** |

> **Key live-only reconciliation findings:**
> 1. **OpenRouter `/api/v1/messages` (+14.3% / +$0.011677 gap):** `agent/budget.py` computes cost locally from Anthropic SDK `response.usage` (`$0.10/$0.50/$0.125/$0.01`, `price_version="anthropic-2026-10-31"`) and receives `msg_*` IDs rather than OpenRouter `gen-*` IDs (`provider_request_id` is `null` on all 16 agent rows). Upstream Haiku 5.5 calls emit thinking/reasoning tokens (64.7% of completion tokens in Director calls were `native_tokens_reasoning`) and route across Bedrock/Vertex/Anthropic with 1h/ephemeral cache write billing differences (`191,422` cache-write tokens × `$0.075/M` diff = `$0.0144`), causing OpenRouter actual `/api/v1/key` charge (`$0.093577`) to exceed local ledger totals (`$0.081900`) by `+$0.011677`.
> 2. **Unledgered provider spend:** Fish Audio TTS (`$0.009840`, `$0.01130/narration-min`) and Job 4 metadata LLM call (`$0.000360`) are not written to `agent_ledger` (`budget_reservations`), causing `GET /v1/agent/costs` and `job.result.media_cost_usd` (`0.0`) to under-report true job COGS.
> 3. **Key guardrail & Replicate account state:** `VS_OPENROUTER_API_KEY` has an OpenRouter key-level guardrail restricting it solely to `anthropic/claude-haiku-5.5` (Sonnet 5.5, Opus 5.5, Gemini 3.8 Flash, GLM 5.3 all returned HTTP 404 `Model blocked by guardrail`). `VS_REPLICATE_API_TOKEN` authenticated (`connorodea`) but `POST /v1/models/black-forest-labs/flux-dev/predictions` returned HTTP 402 `Your account requires credit to run predictions.` — proving the crash-safe reservation release and fallback circuit breaker (`replicate-status.json`) work in production.

## 2. Playable MP4 & Quality Verification (`docs/evidence/vs-13-006/`)

| Artifact | Value / Measurement |
|---|---|
| Primary playable MP4 | `docs/evidence/vs-13-006/output-1080p.mp4` (`44,170,314` bytes / 44.17 MB, SHA-256 `3607062848ddabd9c97a24334931e2543efc855c130c0b1db9cb3b58b45d151a`) |
| 2K (1440p) Export MP4 | `output-1440p.mp4` (`91,883,491` bytes / 91.88 MB, SHA-256 `4d1e918d0d893f0c1c2f9ace2b4e5355e0e044e7c863580998aeb1984e59fbec`; stored in lane dir; `ffprobe-1440p.json` committed here) |
| Video stream (1080p / 1440p) | `h264` (`yuv420p`), `1080×1920` (9:16, 6,577.6 kbps) / `1440×2560` (9:16, 13,887.0 kbps), `30.0 fps` exact |
| Audio stream | `aac`, `48000 Hz`, 2 ch, `178.6 kbps`; `loudnorm` **-14.18 LUFS** (target -14.0 ± 1.0 LU), **-1.48 dBTP**, LRA 5.9 LU |
| Duration & alignment | **52.233 s** (`0.000 s` video/audio drift), 29 animated `pop` captions (last ends at `50.82 s`), 108 words (`124.1 wpm`), 7 scenes (`median_shot_s = 10.8 s`, `cuts_per_min = 3.45`) |
| Visual contact sheet | `docs/evidence/vs-13-006/frames-contact-sheet.jpg` (12 frames @ 0.23 fps, visually inspected) |
| VS-15-007 Scorecard | `docs/evidence/vs-13-006/scorecard.json`: **6/6 numeric checks PASSED**, **technical PASSED**, status `needs_review` solely because no template reference profile exists yet (`publish_gate.open = false`) |
| Render wall times | Job 4 (1080p full pipeline incl. Replicate 402 + Pexels DL + Fish TTS + Whisper + FFmpeg): `457.3 s`; Job 5 (1440p export): `228.1 s` (under host CPU load ~10–15, `VS_RENDER_THREADS=2`) |

## 3. Conversation Turns & Jobs

| Turn | Run ID | Job ID | Mode / Topic | Status | Wall (s) | Agent USD | Provider Ledger USD | Notes |
|---:|---|---|---|---|---:|---:|---:|---|
| 1 | `87de32a4` | `18ca71ff` | Director 15-stage — Deep-sea hydrothermal vents | `failed` | 149.3 | $0.008731 | $0.010669 | Passed brief/angle/outline/script; failed `critic` (`6.8 < 7.5`) after 3 attempts |
| 2 | `b90be235` | `a9e49a17` | Director 15-stage — Octopuses (3 hearts, blue blood) | `failed` | 191.6 | $0.006241 | $0.015766 | False-positive medical trigger on "hearts/blood" → PubMed mismatch; failed `outline` (`5.5 < 7.0`) after 5 attempts |
| 3 | `8d32658a` | `f005441b` | Director 15-stage — Suspension bridges swaying | `failed` | 162.8 | $0.009853 | $0.015239 | Passed brief/angle/outline; failed `critic` (`6.5 < 7.5`) + word budget (`148 vs 112±15%`) after 5 attempts |
| 4 | `191f8935` | `dbc823fb` | Custom 7-scene `[visual]` script + `cinematic` + `pop` captions + `visuals=ai` | **`succeeded`** | 457.3 | $0.008349 | $0.000000* | Rendered **1080×1920 52.233 s MP4**; 14 Replicate reservations released (HTTP 402) → Pexels fallback; +`$0.009840` Fish TTS + `$0.000360` metadata |
| 5 | `2c2dbf7f` | `2dc3c420` | `export_job(..., preset="vertical", resolution="1440p")` | **`succeeded`** | 228.1 | $0.006692 | $0.000000 | Rendered **1440×2560 (2K) 52.233 s MP4**; reused narration & media |

## 4. Complete Per-Call Ledger Table (All 73 Ledger Entries + Unledgered Calls)

### 4a. Agent Model Calls (16 Settled Calls — OpenRouter Anthropic Messages API)

| # | Run ID | Message ID | Wall (s) | Input Tok | Output Tok | Cache Write | Cache Read | Reserved (USD) | Reconciled (USD) | State |
|---:|---|---|---:|---:|---:|---:|---:|---:|---:|---|
| 1 | `87de32a4` | `msg_011Chzngrm2wF9McyvkXZzT7` | 1.27 | 268 | 125 | 27,346 | 0 | $0.006138 | $0.003508 | `settled` |
| 2 | `87de32a4` | `msg_011ChznhFARUXfctqVGTCUMC` | 1.61 | 2,424 | 290 | 0 | 27,346 | $0.006464 | $0.000661 | `settled` |
| 3 | `87de32a4` | `msg_vrtx_011ChznhRiRoCUMkq89JdMSq` | 2.03 | 2,813 | 198 | 27,346 | 0 | $0.006526 | $0.003799 | `settled` |
| 4 | `87de32a4` | `msg_vrtx_011ChznhYRkLsPwG87b3YDrB` | 2.56 | 3,080 | 362 | 0 | 27,346 | $0.006560 | $0.000763 | `settled` |
| 5 | `b90be235` | `msg_vrtx_011ChzoWuVLLMrbRVAPFkzu7` | 2.21 | 3,661 | 349 | 27,346 | 0 | $0.006662 | $0.003959 | `settled` |
| 6 | `b90be235` | `msg_vrtx_011ChzoX9nK386US1YsD6Mbk` | 1.37 | 6,813 | 197 | 0 | 27,346 | $0.007147 | $0.001054 | `settled` |
| 7 | `b90be235` | `msg_vrtx_011ChzoXFTd5JRkcTakkqptL` | 3.01 | 7,079 | 492 | 0 | 27,346 | $0.007182 | $0.001228 | `settled` |
| 8 | `8d32658a` | `msg_vrtx_011Chzp2teZZVXNHr3euNfQv` | 1.83 | 7,798 | 245 | 27,346 | 0 | $0.007309 | $0.004321 | `settled` |
| 9 | `8d32658a` | `msg_011Chzp33Lwo9ARaFg5AjhRc` | 1.95 | 7,209 | 295 | 27,346 | 0 | $0.007213 | $0.004287 | `settled` |
| 10 | `8d32658a` | `msg_011Chzp3BSNBDQixuY4YGVFh` | 2.50 | 7,473 | 448 | 0 | 27,346 | $0.007247 | $0.001245 | `settled` |
| 11 | `191f8935` | `msg_011ChzpbbU7y6XVQdr2cygmu` | 9.83 | 8,253 | 1,809 | 27,346 | 0 | $0.007383 | $0.005149 | `settled` |
| 12 | `191f8935` | `msg_011ChzpcNER4rEjzVjdXnv3s` | 3.25 | 8,126 | 656 | 0 | 27,346 | $0.007377 | $0.001415 | `settled` |
| 13 | `191f8935` | `msg_011Chzpcd68gEA214KMwEkh3` | 6.95 | 8,388 | 1,344 | 0 | 27,346 | $0.007411 | $0.001785 | `settled` |
| 14 | `2c2dbf7f` | `msg_011ChzqC7Cz3EpoXriGQ3Xdt` | 1.74 | 9,030 | 166 | 27,346 | 0 | $0.007523 | $0.004405 | `settled` |
| 15 | `2c2dbf7f` | `msg_011ChzqCDjPc7WPuC1EonBjm` | 1.34 | 7,101 | 182 | 0 | 27,346 | $0.007233 | $0.001075 | `settled` |
| 16 | `2c2dbf7f` | `msg_011ChzqCQmR8yjhQ7YxE8Kzv` | 2.44 | 7,525 | 372 | 0 | 27,346 | $0.007304 | $0.001212 | `settled` |

### 4b. Provider Ledger Calls — OpenRouter Director (43 Settled Calls, Reconciled via `/api/v1/generation`)

| # | Job ID | Operation | Provider Request ID (`gen-*`) | Upstream | Latency (ms) | Prompt Tok | Compl Tok (Reason) | Reserved (USD) | Ledger USD | OR API USD |
|---:|---|---|---|---|---:|---:|---|---:|---:|---:|
| 1 | `18ca71ff` | `openrouter:brief` | `gen-1797213502-dPl4c5Jp4peEvBnxcRW6` | Amazon Bedrock | 3034 | 319 | 491 (260) | $0.010000 | $0.000275 | $0.000275 |
| 2 | `18ca71ff` | `openrouter:entities` | `gen-1797213506-iMBzzVhfZqDvfIq6IDiv` | Google | 1697 | 382 | 256 (229) | $0.050000 | $0.000165 | $0.000165 |
| 3 | `18ca71ff` | `openrouter:angle` | `gen-1797213513-MlYaNVmcBpUyMyHGAw94` | Claude Platform on AWS | 4893 | 519 | 1,058 (793) | $0.050000 | $0.000576 | $0.000575 |
| 4 | `18ca71ff` | `openrouter:angle:judge` | `gen-1797213518-julYLNl2YUv2ANcZA6w3` | Claude Platform on AWS | 6098 | 642 | 1,215 (766) | $0.030000 | $0.000665 | $0.000665 |
| 5 | `18ca71ff` | `openrouter:outline` | `gen-1797213525-bGyWTAvJu48aUi59bOhr` | Claude Platform on AWS | 6763 | 616 | 1,372 (697) | $0.050000 | $0.000741 | $0.000740 |
| 6 | `18ca71ff` | `openrouter:outline:judge` | `gen-1797213532-IlYnMA2RAEoXiLveO9Bn` | Claude Platform on AWS | 5161 | 792 | 971 (517) | $0.030000 | $0.000560 | $0.000559 |
| 7 | `18ca71ff` | `openrouter:script` | `gen-1797213538-AAWeNhftmEm8puUZPnBD` | Google | 13954 | 1,217 | 3,284 (2,165) | $0.050000 | $0.001747 | $0.001746 |
| 8 | `18ca71ff` | `openrouter:script:retry` | `gen-1797213552-FV7P5v933GLzZYw3N8sS` | Claude Platform on AWS | 8238 | 2,527 | 2,211 (1,031) | $0.050000 | $0.001345 | $0.001345 |
| 9 | `18ca71ff` | `openrouter:critic` | `gen-1797213562-NgxjxUoLmDVu7k7EHPgn` | Claude Platform on AWS | 7964 | 1,878 | 1,696 (1,132) | $0.030000 | $0.001026 | $0.001025 |
| 10 | `18ca71ff` | `openrouter:script:rewrite` | `gen-1797213571-GupXW87FW19gzA9STrfH` | Claude Platform on AWS | 7717 | 2,840 | 2,216 (1,061) | $0.050000 | $0.001379 | $0.001378 |
| 11 | `18ca71ff` | `openrouter:script:rewrite` | `gen-1797213579-l3zpnBee7q8I0tNPFiig` | Azure | 6101 | 2,447 | 1,732 (505) | $0.050000 | $0.001100 | $0.001100 |
| 12 | `18ca71ff` | `openrouter:critic` | `gen-1797213586-gPDwOxnBIpIRoLpVzIWy` | Amazon Bedrock | 8593 | 1,928 | 1,816 (1,229) | $0.030000 | $0.001090 | $0.001090 |
| 13 | `a9e49a17` | `openrouter:brief` | `gen-1797214156-K4s4ztRjzMNcuWZREraT` | Claude Platform on AWS | 3460 | 325 | 567 (297) | $0.010000 | $0.000313 | $0.000313 |
| 14 | `a9e49a17` | `openrouter:entities` | `gen-1797214160-zJyBzp02prFPKYylBqzW` | Claude Platform on AWS | 2867 | 388 | 620 (491) | $0.050000 | $0.000346 | $0.000345 |
| 15 | `a9e49a17` | `openrouter:synthesis` | `gen-1797214170-1sot2t8zmS4zaUywTGI6` | Claude Platform on AWS | 11641 | 10,596 | 2,835 (1,563) | $0.050000 | $0.002453 | $0.002452 |
| 16 | `a9e49a17` | `openrouter:angle` | `gen-1797214183-vxTikTgnYT1412nwUrP2` | Claude Platform on AWS | 9919 | 1,659 | 2,207 (1,903) | $0.050000 | $0.001257 | $0.001257 |
| 17 | `a9e49a17` | `openrouter:angle:judge` | `gen-1797214193-5WVxV8cBrXYdAORa6LMA` | Claude Platform on AWS | 6379 | 1,789 | 1,369 (947) | $0.030000 | $0.000855 | $0.000855 |
| 18 | `a9e49a17` | `openrouter:outline` | `gen-1797214200-sDWDYdgtAsRDHWYwuYKA` | Amazon Bedrock | 7282 | 1,801 | 1,712 (911) | $0.050000 | $0.001026 | $0.001026 |
| 19 | `a9e49a17` | `openrouter:outline:judge` | `gen-1797214208-1zdAln6CrrG1De42M1oP` | Claude Platform on AWS | 6693 | 912 | 1,266 (792) | $0.030000 | $0.000717 | $0.000717 |
| 20 | `a9e49a17` | `openrouter:outline` | `gen-1797214215-OSSYY2LK3OCQNC2pDxMd` | Claude Platform on AWS | 11334 | 2,974 | 2,589 (1,861) | $0.050000 | $0.001576 | $0.001576 |
| 21 | `a9e49a17` | `openrouter:outline:judge` | `gen-1797214226-DbQiMjwQImBzcpKnPdAV` | Azure | 6260 | 872 | 1,172 (755) | $0.030000 | $0.000667 | $0.000666 |
| 22 | `a9e49a17` | `openrouter:outline` | `gen-1797214233-6SIoqHhqdiHQUzhtv3Qr` | Claude Platform on AWS | 12202 | 2,933 | 2,720 (1,923) | $0.050000 | $0.001637 | $0.001637 |
| 23 | `a9e49a17` | `openrouter:outline:judge` | `gen-1797214245-qgC4oazWcefw5OPNjE5v` | Claude Platform on AWS | 4617 | 917 | 926 (536) | $0.030000 | $0.000550 | $0.000549 |
| 24 | `a9e49a17` | `openrouter:outline` | `gen-1797214251-hrWqDMcLdEAJtIDakpdp` | Claude Platform on AWS | 14463 | 2,961 | 3,127 (2,425) | $0.050000 | $0.001842 | $0.001841 |
| 25 | `a9e49a17` | `openrouter:outline:judge` | `gen-1797214265-LEGFjmPVMWJWJPd0Olxr` | Claude Platform on AWS | 4435 | 846 | 847 (494) | $0.030000 | $0.000504 | $0.000503 |
| 26 | `a9e49a17` | `openrouter:outline` | `gen-1797214270-YvW9Up2leqWgV0iMts7J` | Claude Platform on AWS | 10224 | 2,825 | 2,378 (1,746) | $0.050000 | $0.001457 | $0.001457 |
| 27 | `a9e49a17` | `openrouter:outline:judge` | `gen-1797214280-Nbhd85sDwkRf2GRO23Dn` | Claude Platform on AWS | 5439 | 800 | 983 (638) | $0.030000 | $0.000566 | $0.000566 |
| 28 | `f005441b` | `openrouter:brief` | `gen-1797214536-mpswaFOYoQObFiNgQmCz` | Anthropic | 2972 | 318 | 452 (200) | $0.010000 | $0.000256 | $0.000255 |
| 29 | `f005441b` | `openrouter:entities` | `gen-1797214539-VhLH37iWnEj5FdTqWGaA` | Claude Platform on AWS | 962 | 381 | 112 (85) | $0.050000 | $0.000094 | $0.000093 |
| 30 | `f005441b` | `openrouter:angle` | `gen-1797214541-XfzjSTjyloCw0Wc5cMKp` | Claude Platform on AWS | 6351 | 539 | 1,429 (1,185) | $0.050000 | $0.000761 | $0.000761 |
| 31 | `f005441b` | `openrouter:angle:judge` | `gen-1797214547-0X2FAtNwwUmcV6qqjFKF` | Claude Platform on AWS | 5751 | 636 | 1,090 (633) | $0.030000 | $0.000603 | $0.000603 |
| 32 | `f005441b` | `openrouter:outline` | `gen-1797214553-jZYafwGqOB43O6ELyPDm` | Claude Platform on AWS | 5573 | 628 | 1,156 (568) | $0.050000 | $0.000635 | $0.000634 |
| 33 | `f005441b` | `openrouter:outline:judge` | `gen-1797214559-oALMiqsN9kaouiRSxTZY` | Claude Platform on AWS | 5230 | 729 | 1,027 (554) | $0.030000 | $0.000581 | $0.000581 |
| 34 | `f005441b` | `openrouter:outline` | `gen-1797214564-zheeFiLDgwPBAgbyG2Xr` | Claude Platform on AWS | 8099 | 1,650 | 1,801 (1,195) | $0.050000 | $0.001055 | $0.001055 |
| 35 | `f005441b` | `openrouter:outline:judge` | `gen-1797214573-kHo1MOqEOuTddFlaoX29` | Claude Platform on AWS | 6125 | 760 | 1,181 (733) | $0.030000 | $0.000660 | $0.000660 |
| 36 | `f005441b` | `openrouter:script` | `gen-1797214579-rfRbuNOFmlhRBOXkZODZ` | Claude Platform on AWS | 8325 | 1,187 | 1,943 (1,127) | $0.050000 | $0.001080 | $0.001079 |
| 37 | `f005441b` | `openrouter:script:rewrite` | `gen-1797214588-2DvOaeOMEspmE2BaLvuP` | Claude Platform on AWS | 6475 | 2,016 | 1,775 (1,026) | $0.050000 | $0.001079 | $0.001078 |
| 38 | `f005441b` | `openrouter:critic` | `gen-1797214595-a3pOkqKUZCtdzVqhevXe` | Claude Platform on AWS | 7662 | 1,522 | 1,584 (1,143) | $0.030000 | $0.000935 | $0.000935 |
| 39 | `f005441b` | `openrouter:script:rewrite` | `gen-1797214603-6Y1fEQ6osBDtLVC1O3cI` | Claude Platform on AWS | 10301 | 2,334 | 2,498 (1,693) | $0.050000 | $0.001468 | $0.001468 |
| 40 | `f005441b` | `openrouter:critic` | `gen-1797214614-U62TQ8a1pP5uZnrKGxwd` | Claude Platform on AWS | 8291 | 1,562 | 1,721 (1,133) | $0.030000 | $0.001007 | $0.001007 |
| 41 | `f005441b` | `openrouter:script:rewrite` | `gen-1797214622-PFwnfn39bFfmxG3aUzMT` | Claude Platform on AWS | 12357 | 2,517 | 2,896 (2,066) | $0.050000 | $0.001683 | $0.001683 |
| 42 | `f005441b` | `openrouter:critic` | `gen-1797214635-gBqxaRxz5fXo50T9Orfo` | Amazon Bedrock | 8568 | 1,622 | 1,776 (1,237) | $0.030000 | $0.001040 | $0.001040 |
| 43 | `f005441b` | `openrouter:script:rewrite` | `gen-1797214645-lr5jFa2Nba61lcwQd7P5` | Claude Platform on AWS | 17036 | 2,514 | 4,146 (3,194) | $0.050000 | $0.002302 | $0.002301 |

### 4c. Provider Ledger Calls — Replicate (14 Released Reservations, HTTP 402 Zero Credit)

| # | Job ID | Operation | Reserved (USD) | Settled (USD) | State | Note |
|---:|---|---|---:|---:|---|---|
| 1 | `dbc823fb` | `replicate video 'Dawn over a towering steel suspension bridge, golden...` | $0.050000 | $0.000000 | `released` | still failed before video dispatch: Replicate POST https://api.replicate.com/v1/models/black-forest- |
| 2 | `dbc823fb` | `replicate image 'Dawn over a towering steel suspension bridge, golden...` | $0.025000 | $0.000000 | `released` | Replicate is unavailable for now (cooldown): Replicate POST https://api.replicate.com/v1/models/blac |
| 3 | `dbc823fb` | `replicate video "Slow-motion wide shot of a suspension bridge's main ...` | $0.050000 | $0.000000 | `released` | still failed before video dispatch: Replicate is unavailable for now (cooldown): Replicate POST http |
| 4 | `dbc823fb` | `replicate image "Slow-motion wide shot of a suspension bridge's main ...` | $0.025000 | $0.000000 | `released` | Replicate is unavailable for now (cooldown): Replicate POST https://api.replicate.com/v1/models/blac |
| 5 | `dbc823fb` | `replicate video 'Extreme close-up of taut steel main cables under ten...` | $0.050000 | $0.000000 | `released` | still failed before video dispatch: Replicate is unavailable for now (cooldown): Replicate POST http |
| 6 | `dbc823fb` | `replicate image 'Extreme close-up of taut steel main cables under ten...` | $0.025000 | $0.000000 | `released` | Replicate is unavailable for now (cooldown): Replicate POST https://api.replicate.com/v1/models/blac |
| 7 | `dbc823fb` | `replicate video 'Aerial view of an open steel truss deck with gaps th...` | $0.050000 | $0.000000 | `released` | still failed before video dispatch: Replicate is unavailable for now (cooldown): Replicate POST http |
| 8 | `dbc823fb` | `replicate image 'Aerial view of an open steel truss deck with gaps th...` | $0.025000 | $0.000000 | `released` | Replicate is unavailable for now (cooldown): Replicate POST https://api.replicate.com/v1/models/blac |
| 9 | `dbc823fb` | `replicate video 'Moody archival-style footage of a bridge twisting vi...` | $0.050000 | $0.000000 | `released` | still failed before video dispatch: Replicate is unavailable for now (cooldown): Replicate POST http |
| 10 | `dbc823fb` | `replicate image 'Moody archival-style footage of a bridge twisting vi...` | $0.025000 | $0.000000 | `released` | Replicate is unavailable for now (cooldown): Replicate POST https://api.replicate.com/v1/models/blac |
| 11 | `dbc823fb` | `replicate video 'Engineers observing a scale bridge model in a wind t...` | $0.050000 | $0.000000 | `released` | still failed before video dispatch: Replicate is unavailable for now (cooldown): Replicate POST http |
| 12 | `dbc823fb` | `replicate image 'Engineers observing a scale bridge model in a wind t...` | $0.025000 | $0.000000 | `released` | Replicate is unavailable for now (cooldown): Replicate POST https://api.replicate.com/v1/models/blac |
| 13 | `dbc823fb` | `replicate video 'Sunset shot of a suspension bridge gently swaying, c...` | $0.050000 | $0.000000 | `released` | still failed before video dispatch: Replicate is unavailable for now (cooldown): Replicate POST http |
| 14 | `dbc823fb` | `replicate image 'Sunset shot of a suspension bridge gently swaying, c...` | $0.025000 | $0.000000 | `released` | Replicate is unavailable for now (cooldown): Replicate POST https://api.replicate.com/v1/models/blac |

### 4d. Unledgered Paid Calls (Captured via Artifacts & Provider Usage APIs)

| Provider | Job ID | Operation | Usage | Latency (s) | Cost (USD) | Source |
|---|---|---|---|---:|---:|---|
| OpenRouter | `dbc823fb` | `metadata` (`anthropic/claude-haiku-5.5`) | 421 in / 643 out | 3.61 | $0.000360 | `metadata.json` |
| Fish Audio | `dbc823fb` | `tts` (`drama-3`, 8 sentences, 589 chars / 52.233 s) | Wallet `$6.600715 → $6.590875` | ~12.4 | $0.009840 | `GET /wallet/self/api-credit` |
| Pexels | `dbc823fb` | 7 HD stock videos (fallback from Replicate HTTP 402) | 7 clips downloaded (73.4 MB) | ~18.0 | $0.000000 | `media.json` |

## 5. Evidence Files Committed in This Directory

- `output-1080p.mp4` — Playable 1080×1920 9:16 H.264/AAC MP4 (52.233 s, 44.17 MB)
- `ffprobe-1080p.json` / `ffprobe-1440p.json` — Full `ffprobe` stream & format dumps for 1080p and 1440p outputs
- `scorecard.json` — VS-15-007 quality scorecard & publish gate state
- `media-measure-1080p.json` — FFmpeg loudness, black-frame, freeze-frame, and span measurements
- `frames-contact-sheet.jpg` — 12-frame visual inspection contact sheet
- `live-run-evidence.json` — Complete machine-readable dump of all 73 ledger entries, 43 OpenRouter generation records, agent traces, job states, and pre/post provider API snapshots (scrubbed, zero secrets)
- `script.json`, `narration.json`, `captions.srt`, `media.json`, `metadata.json`, `timeline.json` — Job 4 pipeline artifacts

