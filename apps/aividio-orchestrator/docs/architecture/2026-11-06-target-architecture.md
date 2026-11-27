# AIVIDIO — target architecture

Source: Connor's hand sketch, 2026-11-06 ([2026-11-06-sketch.jpg](2026-11-06-sketch.jpg)).
Confirmed against the design in [../specs/2026-11-05-orchestrator-design.md](../specs/2026-11-05-orchestrator-design.md).
Status marks: **[built]**, **[partial]**, **[gap]**. Status is as of 2026-11-06.

## Diagram

```
                              AIVIDIO.com
              ┌───────────────────────────────────────────┐
              │  FilmFusion  /  AnimationUnlimited        │  products
              └─────────────────────┬─────────────────────┘
                                    │
   ┌────────────────────────────────┴───────────────────────────────┐
   │ Access points:  Telegram [built]   Slack [gap]                 │
   │                 Webhook -> start a cascade [gap]               │
   └────────────────────────────────┬───────────────────────────────┘
                                    │
                    Hermes parent orchestrator [built, PAUSED]
                    (hermes-1, 10-min tick, lanes-mcp)
                                    │
          ┌─────────────────────────┴─────────────────────────┐
          │                                                   │
   Connor agent [built]  <──── gitamesh [built] ────>  Nate agent [gap]
   (parent, plans)          locks, claims, messages     (second parent)
          │                                                   │
          └───────────────── plan creation ───────────────────┘
                                    │
          ┌──────────────┬──────────┴───┬──────────────┐
          ▼              ▼              ▼              ▼
        Sub1           Sub2           Sub3           Sub4     children [built]
     (Mac claude -p)  (Modal pool)   (VPS shell)    (...)    via runtime adapters
          │              │              │              │
          └──────────────┴──────┬───────┴──────────────┘
                                ▼
                   API gateway [built]   (/v1, API keys, tenants,
                                          rate-limit tiers, quotas)
                                │
                     "video editing API" + MCP (31 tools) [built]
                                │
                          AI agent [built]   (permissions, memory,
                                │             schedules, cost view)
          ┌─────────────────────┼─────────────────────┐
          ▼                     ▼                     ▼
     Tools [built]        Overlays [built]      Resources [partial]
     captions, cuts,      B-roll, zoom,         asset library [built]
     reframe, diarize     hook titles           DaVinci [gap]

   Shared DB [partial]: lane state (SQLite on hermes-1) + Video Studio Postgres.
                        No single store across products yet.

   Feedback loop (left edge of the sketch) [gap]:
     #research  #trends  #video-analytics  #scheduled
          │
          ▼
     analytics ingestion -> RLHF (human feedback) -> predictive
     recommendations with a confidence score -> back into plan creation
```

## Gaps, in build order

| # | Gap | Depends on | Tracker |
|---|---|---|---|
| 1 | Resume Hermes (OpenRouter credit is negative) | Connor tops up credit | `docs/PHASE2.md` "To go live" |
| 2 | YouTube Analytics ingestion tied to jobs | publication records (VS-12-003) | VS-12-007 |
| 3 | Trend and idea research lane | — | VS-09-008 |
| 4 | Webhook trigger that starts a cascade | Hermes live | new |
| 5 | Recommendations with a confidence score | #2 (real data first) | new |
| 6 | Human feedback capture (RLHF signal) | #2, #5 | new |
| 7 | Slack access point | Hermes live | spec §11 open item |
| 8 | DaVinci Resolve as a resource | licence key on a render host | new |
| 9 | Nate agent as a second parent | Connor decides the model | see open question |
| 10 | One shared DB across products | — | new |

## Rules the sketch implies

- Children never call tools directly. Every child calls the API gateway, so auth, tenant isolation,
  rate limits and quotas apply to every lane.
- gitamesh coordinates code work (locks, claims). Hermes coordinates lanes. They stay separate.
- A recommendation shows a confidence score only when it is computed from ingested analytics.
  No fixed or example values.

## Open question

- **Nate agent.** Is it a second parent orchestrator with its own lanes and budget, or a tenant-scoped
  agent under the one Hermes parent? The current spec has one orchestrator only.
