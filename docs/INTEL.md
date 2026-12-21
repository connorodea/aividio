# Channel & Topic Intelligence (`video_studio.intel`)

`src/video_studio/intel/` provides pure, typed, tenant-scoped library modules for reference-video format extraction, search-demand measurement, long-tail niche research, cohort narration norms, age-matched channel benchmarking, YouTube Data API v3 outlier discovery, and source-attributed trend & topic research.

HTTP API routes (`/v1/intel/*` via `intel_api.py`), GraphQL types (`gql/intel.py`), CLI commands (`video-studio intel`), and MCP tools (`video-studio-mcp`) expose official-API trend/topic suggestions, outlier discovery, reference inspection, quota status, and tenant-sealed YouTube Data API key management.

## Design Invariants

1. **Offline by default.** Every networked or paid lookup sits behind a `Protocol` (`ReferenceVideoProvider`, `AutocompleteProvider`, `DemandProvider`, `CohortProvider`, combined as `IntelProvider`). When no provider is supplied, functions use `OfflineIntelProvider`, which makes zero network calls, reads no environment variables, and produces deterministic outputs from SHA-256 hashes of its inputs.
2. **Strict tenant isolation.** Every persisted artifact, history file, cache entry, and temporary directory lives under `<data_dir>/tenants/<tenant_id>/intel/` via `tenant_intel_dir(data_dir, tenant_id, ...)`. Path segments are sanitized with `safe_slug()` and checked with `Path.is_relative_to()` so crafted slugs or IDs cannot cross tenant boundaries.
3. **Per-tenant sealed credentials, never `os.environ`.** Paid provider keys are sealed and opened per tenant with `seal_tenant_api_key()` and `open_tenant_api_key()`, backed by `video_studio.tenant_secrets` (`AES-256-GCM` keyed from `Settings.signing_secret` with `tenant_id` as associated data).
4. **Opt-in paid stages & typed errors.** Paid calls require explicit opt-in (`allow_paid=True` on `HttpIntelProvider`, `validate_demand=True` on `pick_best_topic`). Failures raise `ProviderError(message, retryable=...)` (`retryable=True` for timeouts, transport errors, HTTP 429, and 5xx; `retryable=False` for disabled gates, missing/invalid credentials, HTTP 4xx, and malformed responses).
5. **Data-driven or caller-supplied parameters.** Thresholds, windows, weights, age bands, and high-value intent terms are either computed from the observed input distribution (such as transcript pause quartiles or cohort WPM quartiles) or passed in explicitly by the caller via frozen dataclasses.

---

## Modules, Inputs, and Outputs

### 1. `video_studio.intel.providers`

Defines the external provider boundary, deterministic offline implementation, opt-in HTTP client, and tenant-isolation helpers.

| Symbol | Inputs | Output |
|---|---|---|
| `OfflineIntelProvider` | Seed strings, video IDs/URLs, channel URLs/IDs, `work_dir: Path` | Deterministic `ReferenceVideo`, suggestion lists, trend dicts, transcript batches, and channel video lists |
| `HttpIntelProvider` | `tenant_id: UUID`, `allow_paid: bool = False`, `sealed_api_key: str \| None`, `api_base_url: str`, `settings: Settings \| None`, `client: httpx.Client \| None` | Live HTTP implementations of all `IntelProvider` methods; raises `ProviderError(retryable=...)` |
| `tenant_intel_dir(data_dir, tenant_id, *parts)` | `data_dir: Path`, `tenant_id: UUID`, relative segment names | Verified `Path` under `<data_dir>/tenants/<tenant_id>/intel/` |
| `seal_tenant_api_key` / `open_tenant_api_key` | `tenant_id: UUID`, `plaintext` or `sealed: str`, optional `settings: Settings` | Sealed `v1:...` ciphertext or decrypted credential string |

### 2. `video_studio.intel.format_spec`

Extracts a reusable format specification (structure, cadence, visual palette, chapter beats, and style brief) from a reference video.

- **Inputs:**
  - `ReferenceVideo` (`video_id`, `source_url`, `title`, `channel`, `duration_s`, `transcript` segments `[{"start", "duration", "text"}]`, `scene_times`, `frame_paths`, metadata) or `url_or_id: str` via `extract_format_spec(...)`.
  - Optional `FormatSpecOptions` (`palette_colors`, `quantize_step`, `sample_frames`, `scene_threshold`, `hook_window_s`, `close_window_s`, `long_pause_s`, `min_chapter_gap_s`, `cut_proximity_s`, `style_thresholds: StyleThresholds`) and optional `cohort: Mapping` baseline.
- **Key functions:** `extract_format_spec`, `build_format_spec`, `dominant_palette`, `quantize_color`, `compute_cadence`, `detect_chapter_beats`, `transcript_window`, `derive_style_brief`, `extract_video_id`, `hhmmss`, `save_format_spec`, `load_format_spec`, `format_spec_path`.
- **Outputs:** Format-spec dict containing:
  - `structure`: `{"scene_cuts", "avg_scene_length_s", "cuts_per_minute"}`
  - `narration`: `{"total_words", "wpm", "transcript_segments", "cadence": {"median_gap_s", "p90_gap_s", "p99_gap_s", "long_pause_threshold_s", "long_pauses"}}`
  - `hook` and `cta_or_close`: `{"window_s": [start, end], "text": str}` (defaults to proportional fractions of `duration_s` unless overridden)
  - `chapter_beats`: `[{"timestamp", "hhmmss", "gap_s", "near_scene_cut"}]`
  - `visual_palette`: `[{"rgb": [r, g, b], "hex": "#rrggbb", "share": float}]`
  - `derived_style_brief`: `{"narration_pace", "narration_wpm_target", "visual_style", "avg_scene_length_target_s", "tone_hint", "duration_target_s", "hook_pattern", "palette_hex"}`
- **Tenant path (when persisted):** `<data_dir>/tenants/<tenant_id>/intel/specs/<video_id>.json`.

### 3. `video_studio.intel.topic_demand`

Scores search-demand level and trend slope over time-series buckets (excluding incomplete trailing `partial` buckets by default) and blends measured demand onto heuristic topic scores.

- **Inputs:**
  - `topics: Sequence[str]`, `geo: str`, `timeframe: str`, `DemandConfig` (`demand_window`, `slope_window`, `w_demand`, `w_slope`, `demand_scale`, `include_partial`).
  - Optional `provider: DemandProvider`, `data_dir: Path`, `tenant_id: UUID`, `cache_ttl_s: int`, `degrade_on_error: bool = False`.
- **Key functions:** `measure_topics`, `expand_related_queries`, `demand_score`, `trend_slope`, `metrics`, `blend_score`, `series_values`, `first_item`, `related_terms`, `demand_cache_path`.
- **Outputs:**
  - `measure_topics(...) -> (dict[topic, {"demand", "slope", "buckets", "granularity", "stale"}], list[error_str])`
  - `blend_score(base, measured, ...)` -> `float` (`base` returned unchanged when `measured` is `None` or empty so unknown topics are not penalized).
- **Tenant cache path:** `<data_dir>/tenants/<tenant_id>/intel/demand_cache/<sha256>.json`.

### 4. `video_studio.intel.niche_research`

Expands channel topic seeds into concrete long-tail angles, removes forbidden phrases and topics used within the deduplication window, and ranks survivors using caller-supplied weights and high-value terms.

- **Inputs:**
  - `channel: Mapping` (`channel.slug`, `channel.niche`, `content.topic_themes`, `content.forbidden_topics`, `content.high_value_terms`, `duplicate_topic_block_days`, optional `scoring` weights).
  - Optional `ScoringConfig` (`w_demand`, `w_rpm`, `w_specificity`, `ideal_words_low`, `ideal_words_high`, `long_word_penalty`, `high_value_terms`, `rpm_boost_cap`), `AutocompleteProvider`, `DemandProvider`, `data_dir: Path`, `tenant_id: UUID`.
- **Key functions:** `research_niche`, `pick_best_topic`, `validate_ranked`, `expand_topics`, `rank_topics`, `score_topic`, `rpm_boost`, `specificity_score`, `is_forbidden`, `normalize_topic`, `blocked_topics`, `load_used_topics`, `record_topic`, `save_competitor_seeds`, `competitor_seeds`, `topics_state_path`, `competitor_state_path`.
- **Outputs:**
  - `research_niche(...) -> list[tuple[topic, score]]` (descending score, deterministic alphabetical tie-break).
  - `pick_best_topic(...) -> str | None`.
- **Tenant state paths:**
  - `<data_dir>/tenants/<tenant_id>/intel/channels/<slug>/topics.json`
  - `<data_dir>/tenants/<tenant_id>/intel/channels/<slug>/competitors.json`

### 5. `video_studio.intel.cohort`

Builds niche-wide narration distributions (`median`, `p25`, `p75`, `n`, `strictness`) across channel transcripts and runs age-matched `views_per_day` benchmarks comparing a tenant's channel against competitor channels.

- **Inputs:**
  - Cohort narration spec: `channel_url: str`, `CohortOptions` (`top_n`, `min_duration_s`, `language`, `hook_window_s`, `strictness_iqr_ratio`, `min_convention_share`, `separators`), `CohortProvider`.
  - Benchmarks: `channel: Mapping` (`channel.slug`, `channel.youtube_channel_id`, `competitors.channel_ids`, optional `min_duration_s`, `max_age_days`), `BenchmarkOptions` (`age_buckets`, `min_bucket_n`, `min_duration_s`, `max_age_days`, `min_age_floor_days`), `CohortProvider`.
- **Key functions:**
  - Cohort spec: `fetch_and_build_cohort`, `build_cohort`, `video_metrics`, `distribution`, `dominant_separator`, `prompt_block`, `transcript_segments`, `word_count`, `window_text`, `title_separator`, `channel_slug_from_url`, `save_cohort_spec`, `load_cohort_spec`, `cohort_spec_path`.
  - Benchmarks: `run_benchmark`, `cohort_baseline`, `compare_videos`, `percentile_rank`, `summarize_benchmark`, `benchmark_trend`, `normalize_video`, `keep_video`, `dedupe_videos`, `age_bucket`, `parse_relative_age`, `parse_duration`, `parse_views`, `append_benchmark_row`, `load_benchmark_rows`, `benchmark_ledger_path`.
- **Outputs:**
  - Cohort spec dict with distributions for `wpm`, `duration_s`, `words`, `hook_words`, `title_chars`, `title_convention`, `auto_caption_share`, and `prompt_block()` guidance text.
  - Benchmark summary dict with `baseline` per age bucket (`median`, `p75`, `n`, `reliable`), per-video `vs_cohort` ratios and `percentile` ranks, `median_vs_cohort`, `median_percentile`, and `benchmark_trend()` deltas across runs.
- **Tenant paths:**
  - `<data_dir>/tenants/<tenant_id>/intel/cohorts/cohort_<slug>.json`
  - `<data_dir>/tenants/<tenant_id>/intel/channels/<slug>/benchmarks.jsonl`

---

## Enabling Paid / Networked Stages

Paid stages are disabled unless explicitly opted into with a tenant-sealed API key:

```python
import uuid
from pathlib import Path
from video_studio.config import get_settings
from video_studio.intel import (
    HttpIntelProvider,
    pick_best_topic,
    seal_tenant_api_key,
)

settings = get_settings()  # VS_SIGNING_SECRET must be set
tenant_id = uuid.UUID("00000000-0000-0000-0000-000000000001")

# 1. Seal the tenant's upstream credential at onboarding time (store ciphertext per tenant).
sealed_key = seal_tenant_api_key(tenant_id, "<tenant-upstream-api-key>", settings=settings)

# 2. Construct HttpIntelProvider with allow_paid=True when the caller opts into paid validation.
provider = HttpIntelProvider(
    tenant_id=tenant_id,
    allow_paid=True,
    sealed_api_key=sealed_key,
    api_base_url="https://intel-upstream.example.com",
    settings=settings,
)

# 3. Opt into paid demand validation on the top shortlist candidates, with tenant-scoped caching.
best_topic = pick_best_topic(
    channel={
        "channel": {"slug": "woodshop", "niche": "hand tool woodworking"},
        "content": {
            "topic_themes": ["chisel sharpening", "workbench joinery"],
            "forbidden_topics": ["chainsaw"],
            "high_value_terms": ["budget", "beginner", "starter"],
        },
        "duplicate_topic_block_days": 30,
    },
    provider=provider,
    demand_provider=provider,
    validate_demand=True,
    validate_top=5,
    data_dir=Path(settings.data_dir),
    tenant_id=tenant_id,
)
```

If `allow_paid=False`, the credential belongs to a different `tenant_id`, or the upstream endpoint fails, `HttpIntelProvider` raises `video_studio.providers.base.ProviderError` with `retryable=True` (transient 429/5xx/network timeout) or `retryable=False` (configuration, auth, or validation error).

---

## Reference profile

`video_studio.intel.profile` derives a template's pace, structure, and geometry profile strictly from measured properties of a reference video (`ffprobe` stream inspection + `ffmpeg` `select=gt(scene,T),showinfo` hard-cut detection) and optional captions/chapters, with zero hardcoded pace target constants.

- **Inputs:**
  - `video_path: str | Path` — local video file path, or an `http(s)://` URL when an explicit `media_provider: ProfileMediaProvider` is supplied (`OfflineProfileMediaProvider` stages a local fixture video offline; `HttpProfileMediaProvider` requires `allow_network=True`, opens optional per-tenant credentials via `open_tenant_api_key`, and maps HTTP `429` / `5xx` / timeouts / transport failures to `ProviderError(retryable=True)`).
  - Optional `captions_text: str | None` — plain transcript text, WebVTT (including inline cue timestamps and roll-up lines), or SRT captions used to measure `word_count` and `wpm`.
  - Optional `chapters: Sequence[Mapping | float | int] | None` — chapter spans (`start_time`/`end_time` or `duration_s`) or start timestamps used to measure `chapter_count` and `chapter_lengths_s`.
  - `tenant_id: UUID`, `data_dir: Path`, optional `scene_threshold: float = 0.30` (`DEFAULT_SCENE_THRESHOLD`, the `ffmpeg` `select=gt(scene,T)` threshold in `(0, 1]`), optional `profile_id: str | None`, and `timeout_s: float = 120.0`.
- **Key symbols:** `build_profile`, `assemble_profile`, `ReferenceProfile`, `ShotLengthDistribution`, `VideoStreamProbe`, `ProfileMediaError`, `ProfileMediaProvider`, `OfflineProfileMediaProvider`, `HttpProfileMediaProvider`, `probe_video_stream`, `detect_hard_cuts`, `parse_showinfo_cut_times`, `compute_shot_lengths`, `count_caption_words`, `compute_chapter_lengths`, `save_profile`, `load_profile`, `profile_path`.
- **Outputs (`ReferenceProfile` / `profile.json`):**
  - `duration_s: float`, `width: int`, `height: int`, `fps: float`
  - `word_count: int | None`, `wpm: float | None` (`None` when `captions_text` is omitted)
  - `chapter_count: int | None`, `chapter_lengths_s: tuple[float, ...] | None` (`None` when `chapters` is omitted)
  - `cut_times_s: tuple[float, ...]`, `cuts_per_min: float`, `scene_threshold: float`
  - `shot_lengths: ShotLengthDistribution` (`median`, `mean`, `p10`, `p90`, `count`; when 0 hard cuts are detected, `count == 1` and `median == mean == p10 == p90 == duration_s`)
- **Tenant paths:**
  - Default: `<data_dir>/tenants/<tenant_id>/intel/profiles/profile.json`
  - Named (`profile_id`): `<data_dir>/tenants/<tenant_id>/intel/profiles/<slug>/profile.json`
  - URL staging scratch (cleaned up after extraction): `<data_dir>/tenants/<tenant_id>/intel/scratch/profile_*/`
- **Template pace targets:** `TemplatePaceTargets` and `derive_template_pace(profile)` / `profile.pace_targets()` compute every template pace target strictly from the measured `ReferenceProfile` with zero pace target constants.
- **Analysis-only provenance & downloads:** `video_studio.intel.reference_download` (`YtDlpReferenceMediaProvider`, opt-in behind `VS_REFERENCE_DOWNLOADS=true`, strict host allow-list, <=480p, duration/size caps, atomic daily tenant quota, server-wide takedown blocklist, `video_studio.proc.run_bounded` execution, and post-analysis media deletion + 24 h worker sweep) marks derived outputs `reference-analysis-only`, which `Timeline.require_renderable()` and `render.render()` refuse to render.
- **Surfaces (VS-15-001):**
  - REST (`src/video_studio/intel_api.py`): `POST/GET /v1/intel/reference-profiles`, `GET/DELETE /v1/intel/reference-profiles/{profile_id}`, `POST/GET /v1/intel/format-profiles`, `GET /v1/intel/format-profiles/{profile_id}`, `POST /v1/intel/topic-demand`, `POST /v1/intel/niche`.
  - GraphQL (`src/video_studio/gql/intel.py`): `referenceProfiles`, `referenceProfile`, `formatProfiles`, `formatProfile`, `profileReference`, `deleteReferenceProfile`, `analyzeReferenceFormat`, `measureTopicDemand`, `researchNiche`.
  - CLI (`src/video_studio/cli_intel.py`): `video-studio intel profile <url|file>`, `video-studio intel profiles list|show|delete`, `video-studio intel format-profiles analyze|list|show`, `video-studio intel topic-demand`, `video-studio intel niche`.
  - MCP (`src/video_studio/mcp_server.py`) & Agent tools (`src/video_studio/agent/tools.py`): `profile_reference`, `list_reference_profiles`, `get_reference_profile`, `delete_reference_profile`, `analyze_reference_format`, `list_format_profiles`, `get_format_profile`, `measure_topic_demand` / `topic_demand`, `research_niche`.

---

## Trend, Topic Suggestion & Outlier Research (VS-09-008)

- **`video_studio.intel.outliers`**: Official **YouTube Data API v3** (`search.list`, `videos.list`, `channels.list`, `playlistItems.list`) outlier discovery (`YouTubeDataApiOutlierProvider`) plus deterministic `OfflineOutlierProvider` for tests. Scores `outlier_score = views / median(channel recent uploads)` and `views_per_sub`, enforces Shorts filtering (`<= 180s`), accounts exact quota units (`search=100`, `list=1`), and persists reports under `<data_dir>/tenants/<tenant_id>/intel/outliers/<report_id>/outliers.json`.
- **`video_studio.intel.trends`**: Turns official-source discovery results into deduplicated, ranked `TopicSuggestion` entries with explicit `TopicSource` attribution (`provider`, `license_type`, `query`, `video_id`, `video_url`, `title`, `channel_id`, `channel_title`, `published_at`, `views`, `duration_s`, `is_short`, `outlier_score`, `views_per_sub`). Filters optional channel forbidden/used topics and persists under `<data_dir>/tenants/<tenant_id>/intel/trends/<report_id>/trends.json`.
- **`video_studio.intel_service`**: Shared tenant-scoped service enforcing 30-day retention, tenant-sealed YouTube Data API key precedence (`tenants.youtube_data_api_key_sealed`) over server `VS_YOUTUBE_DATA_API_KEY`, atomic file-locked per-plan daily quota caps (`VS_YOUTUBE_DAILY_QUOTA_FREE=300`, `PRO=3000`, `BUSINESS=8000`), and 404 isolation across tenants.
- **Surfaces:**
  - REST (`src/video_studio/intel_api.py`): `POST/GET /v1/intel/trends`, `GET/DELETE /v1/intel/trends/{report_id}`, `POST/GET /v1/intel/outliers`, `GET/DELETE /v1/intel/outliers/{report_id}`, `GET /v1/intel/reference`, `GET /v1/intel/quota`, `PUT /v1/intel/youtube-key`.
  - GraphQL (`src/video_studio/gql/intel.py`): `trendReports`, `trendReport`, `outlierReports`, `outlierReport`, `referenceVideo`, `researchQuota`, `researchTrends`, `deleteTrendReport`, `discoverOutliers`, `deleteOutlierReport`.
  - CLI (`src/video_studio/cli_intel.py`): `video-studio intel trends|outliers|reference|quota|youtube-key ... --json`.
  - MCP (`src/video_studio/mcp_server.py`): `research_trends`, `list_trend_reports`, `get_trend_report`, `delete_trend_report`, `discover_outliers`, `list_outlier_reports`, `get_outlier_report`, `delete_outlier_report`, `inspect_reference_video`, `get_research_quota`.

---

## Opportunity Ranker & Format Cost Envelopes (VS-15-008)

- **`video_studio.intel.opportunities`**: Reuses `intel/cohort.py` (`age_bucket`, `channel_scale_bucket`, `comparable_outlier_stats`) and `intel/topic_demand.py` (`seasonality_metrics`, `series_values`, `demand_score`, `trend_slope`) to score and rank candidate video opportunities:
  - **Outlier score**: `views / median(comparable views)` across comparable videos matching `(format, age_bucket, channel_scale)`. Stores `outlier_score`, `comparable_median_views`, `comparable_count` (`n`), and `comparable_evidence_ids` on every candidate.
  - **Competition & seasonality**: Computed from stored demand series and comparable-video counts; `OfflineOpportunityProvider` derives synthetic inputs strictly from SHA-256 `input_hash`, yielding identical outputs for identical input hashes.
  - **Production suitability**: Scores each candidate against its format's declared programmatic and generative cost envelope (`FormatCostEnvelope`). Any candidate whose format declares no cost envelope is left in `unranked` (`reason="format declares no cost envelope"`), never defaulted.
  - **Strict `RankedOpportunityRecord` schema**: Requires `topic`, `audience`, `original_angle`, `comparable_evidence_ids`, `estimated_effort`, `format`, `confidence` (including `basis`), and `rationale` with `extra="forbid"`.
- **Tenant-scoped storage:**
  - Format envelopes: `<data_dir>/tenants/<tenant_id>/intel/format_envelopes/<slug>.json`
  - Opportunity reports: `<data_dir>/tenants/<tenant_id>/intel/opportunities/<report_id>/opportunities.json` (30-day retention, 404 cross-tenant)
- **Surfaces:**
  - REST (`src/video_studio/intel_api.py`): `PUT/GET/DELETE /v1/intel/format-envelopes/{format_name}`, `GET /v1/intel/format-envelopes`, `POST /v1/intel/opportunities/rank`, `GET /v1/intel/opportunities`, `GET/DELETE /v1/intel/opportunities/{report_id}`.
  - GraphQL (`src/video_studio/gql/intel.py`): `formatEnvelopes`, `formatEnvelope`, `opportunityReports`, `opportunityReport`, `upsertFormatEnvelope`, `deleteFormatEnvelope`, `rankOpportunities`, `deleteOpportunityReport`.
  - CLI (`src/video_studio/cli_opportunities.py`): `video-studio opportunities envelopes set|list|show|delete`, `video-studio opportunities rank|list|show|delete` (all support `--json`).
  - MCP (`src/video_studio/mcp_server.py`): `upsert_format_envelope`, `list_format_envelopes`, `get_format_envelope`, `delete_format_envelope`, `rank_opportunities`, `list_opportunity_reports`, `get_opportunity_report`, `delete_opportunity_report`.
