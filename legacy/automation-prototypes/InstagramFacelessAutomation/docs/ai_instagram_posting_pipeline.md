# AI Instagram Posting Automation

## Goal
Build a service that ingests AI-generated assets (video, captions, hashtags), validates them, and publishes to Instagram theme pages automatically while respecting Meta platform limits and ensuring observability.

## High-Level Flow
1. **Content Request Trigger**
   - Scheduled cadence (e.g., 4x daily per page) or performance-driven (post more if recent views < target).
   - Prefect/Temporal task triggers a new content job.
2. **Content Generation**
   - Use LLM workflow to ideate hook, script, CTA.
   - Generate media via video/image model or template tool; upload to storage (S3).
   - Run quality checks (duration, resolution, watermark detection) before publish.
3. **Post Assembly**
   - Compose caption/hashtags from template library tuned for niche.
   - Select cover frame/thumbnail.
   - Persist `ContentJob` record with artifacts + metadata.
4. **Publishing**
   - Preferred: Meta Graph API (`/me/media`) for Instagram Business/Creator accounts.
   - Fallback: Secure mobile automation (Appium + device farm) when API access unavailable.
   - On success, record `instagram_media_id` and publish timestamp.
5. **Post-Publish Analytics**
   - Poll insights (views, reach, likes, saves) after 1h/24h/72h.
   - Update revenue estimates (views / 1000 * $3 CPM) and feed into strategy model.

## Component Diagram
```
┌────────────────────┐
│ Prefect Flow       │
└───────┬────────────┘
        ▼
┌────────────────────┐      ┌───────────────────────┐
│ Content Generator  │───→  │ Media Validator       │
└────────────────────┘      └──────────┬────────────┘
                                       ▼
                               ┌──────────────┐
                               │ Post Builder │
                               └──────┬───────┘
                                      ▼
                            ┌────────────────────┐
                            │ Publishing Service │
                            └──────┬─────────────┘
                                   ▼
                        ┌─────────────────────────┐
                        │ Insights Collector      │
                        └─────────────────────────┘
```

## Graph API Posting Sequence
1. **Upload Container**
   - `POST https://graph.facebook.com/v19.0/{ig_user_id}/media`
   - Params: `image_url` or `video_url`, `caption`, `access_token`.
   - Response returns `creation_id`.
2. **Publish Media**
   - `POST https://graph.facebook.com/v19.0/{ig_user_id}/media_publish`
   - Params: `creation_id`, `access_token`.
   - Response returns `media_id`.
3. **Check Status**
   - `GET https://graph.facebook.com/v19.0/{creation_id}?fields=status_code`
   - Poll until `FINISHED`.
4. **Insights**
   - `GET https://graph.facebook.com/v19.0/{media_id}/insights`
   - Metrics: `impressions`, `reach`, `plays`, etc.

### Requirements
- Instagram account must be Business/Creator linked to a Facebook Page.
- App must have `instagram_basic`, `instagram_content_publish`, and `pages_show_list` permissions.
- Daily publishing limit: 25 API-created media per account.
- Video must be < 60s for Reels (API limited) or follow meta guidelines.

## Mobile Automation Fallback
- Use Appium + connected phone (or BrowserStack/Appetize) with secure credentials.
- Script actions: open Instagram, select media from shared folder, paste caption, add hashtags, publish.
- Mitigate detection: random delays, mimic human interactions, rotate proxies/IP.
- High operational overhead; only use if Graph API access not feasible.

## Data Contracts
```yaml
ContentJob:
  id: uuid
  page_id: uuid
  niche: string
  script: string
  status: enum[queued, generating, ready, publishing, live, failed]
  assets:
    media_type: string  # image | video
    remote_url: string
    local_path: path
    thumbnail_url: string
    extra:
      hook: string
      s3_key: string
  caption: string
  hashtags: [string]
  scheduled_at: datetime
  post_result:
    media_id: string
    published_at: datetime
    failure_reason: string
    insights: object
    estimated_revenue: number
```

## Orchestration (Prefect Example)
```python
from prefect import flow, task

from pipeline.config import load_page_configs
from pipeline.content import ContentComposer
from pipeline.instagram import InstagramPublisher
from pipeline.post_builder import build_post
from pipeline.settings import load_settings
from pipeline.validate import validate_media


@task
def create_post(page_config):
    settings = load_settings()
    composer = ContentComposer(settings=settings)
    publisher = InstagramPublisher(page_config.credentials, api_version=settings.graph_api_version)
    job = composer.create_job(page_config)
    validate_media(job)
    payload = build_post(job)
    media_id = publisher.publish(job, payload)
    return media_id


@flow
def daily_instagram_posts():
    for page in load_page_configs():
        create_post.submit(page)


if __name__ == "__main__":
    daily_instagram_posts()
```

## Repository Implementation Notes
- `pipeline/content.ContentComposer` orchestrates OpenAI scripting, Pillow-based image rendering, and optional S3 upload.
- `pipeline/generation/script.OpenAIScriptGenerator` builds hooks, scripts, captions, and hashtag sets.
- `pipeline/generation/media.ImageStoryGenerator` renders 1080x1350 images from hooks/scripts for carousel-ready posts.
- `pipeline/storage/s3.upload_media` pushes rendered assets to S3 (public or presigned URLs) for Graph API ingestion.
- `pipeline/instagram.InstagramPublisher` wraps the Graph API with retry/backoff, automatic status updates, and optional insights polling.
- `pipeline/metrics` turns insights into estimated revenue at the configured CPM.
- `pipeline/persistence.write_job_snapshot` stores every job outcome under `var/jobs/` for audit and debugging.
- `scripts/post_once.py` provides a CLI entrypoint to run a posting cycle without Prefect.
- Configuration lives in `config/pages.yaml` (copy from `config/pages.example.yaml`) and environment variables (`OPENAI_API_KEY`, `AWS_*`, `GRAPH_API_VERSION`, etc.).

## Setup Checklist
- `pip install -r requirements.txt`
- `cp config/pages.example.yaml config/pages.yaml` and populate handles, credentials, S3 bucket info.
- Export secrets/env vars: `OPENAI_API_KEY`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_REGION`, `GRAPH_API_VERSION` (optional), `PIPELINE_OUTPUT_DIR` (optional), `PIPELINE_USE_PRESIGNED=1` if the bucket blocks public ACLs.
- Ensure FFmpeg/ImageMagick fonts are available for Pillow text rendering on the host.
- Run a dry-run: `OPENAI_API_KEY=... python scripts/post_once.py` (with `PIPELINE_USE_PRESIGNED=1` for private buckets).
- Instagram requires the asset URL to be publicly accessible. Configure the S3 bucket/presigned URLs before running the publisher.

## Observability
- Log job transitions (`job.status`).
- Capture API response bodies for debugging.
- Alerts on publish failures or repeated throttling.
- Persisted job snapshots in `var/jobs/` include payloads, insights, and estimated revenue for post-hoc analysis.
- Dashboard: posts/day, publish success rate, view-to-revenue conversion.

## Security
- Store tokens/credentials in Vault or AWS Secrets Manager.
- Rotate Meta tokens using system user tokens + refresh job.
- Limit access via role-based permissions for operators.

## Testing Strategy
- Unit test post builder (hashtags, caption length).
- Mock Graph API to validate publishing flow.
- Integration test with sandbox IG account.
- QA pipeline manually before scaling to production pages.
