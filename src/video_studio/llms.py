"""The text of GET /llms.txt: what an agent needs to use this API, following the llmstxt.org layout."""

# ruff: noqa: E501

TEXT = """# Video Studio

> API that turns a topic or script into a narrated, captioned vertical video (1080x1920 MP4), and captions videos you upload.

Base URL: {base}
Auth: send `Authorization: Bearer <api-key>` on every /v1 request. An unknown key gets 401.
Requests and responses are JSON. A 429 carries Retry-After. Another tenant's resource is 404.

## Make a video

1. POST /v1/jobs with {{"topic": "How tides work"}}. Optional: template, voice, speed, visuals, script, transition, effects, webhook_url. The answer is 202 with the job `id`. Send an Idempotency-Key header to retry safely.
2. Wait: pass webhook_url, or poll GET /v1/jobs/{{id}} until status is succeeded, failed or cancelled. A render takes minutes, so poll no faster than every 10 s.
3. GET /v1/jobs/{{id}}/files returns download links for the video and its captions.

Options: GET /v1/templates, GET /v1/voices, GET /v1/visuals, GET /v1/transitions, GET /v1/caption-styles.
Review a script first: POST /v1/drafts, PATCH /v1/drafts/{{id}}, POST /v1/drafts/{{id}}/render.
Caption your own video: POST /v1/uploads, then POST /v1/jobs with source_upload_id.

## Webhooks

POST /v1/webhooks/secret once and store the secret; it is shown one time. A job with webhook_url gets one signed POST when it finishes.
X-VS-Signature is `t=<unix seconds>,v1=<hex>`: HMAC-SHA256 with the secret over `<t>.<raw body>`. Deliveries can repeat: dedupe on X-VS-Delivery.
Delivery state: GET /v1/jobs/{{id}}/webhook.

## MCP

The stdio MCP server has the tools create_job, job_status, job_files, list_templates, list_voices.
Install the `mcp` extra of the video-studio package, set VS_API_URL and VS_API_KEY, and run `video-studio-mcp`.

## Docs

Full route reference: docs/API.md in the Video Studio source. Ask the operator for a copy.
"""


def render(base_url: str) -> str:
    return TEXT.format(base=base_url.rstrip("/"))
