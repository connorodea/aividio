# Video Studio — Phase 0 executable scaffold

This is a **working job API and FFmpeg smoke-test renderer**, not yet a topic-to-video generator. It intentionally does not claim to integrate MoneyPrinterTurbo until its source has been cloned, pinned, and tested.

## Run

```bash
docker compose up --build -d
curl http://localhost:8080/health
curl -X POST http://localhost:8080/jobs -H 'Content-Type: application/json' -d '{"topic":"How AI changes video production"}'
curl http://localhost:8080/jobs/<returned-id>
```

Completed MP4 files persist in the `video_data` Docker volume. No authentication is included: the port is bound to localhost only. Do not expose this service publicly.

## Next implementation steps

1. Pin and vendor the upstream MoneyPrinterTurbo MIT repository after an actual code/dependency audit.
2. Add a `VideoEngine` adapter that translates `topic`, `script`, `voice`, `aspect_ratio`, and asset choices to the upstream API, with retries and cancellation.
3. Replace in-process threads with Celery + Redis and add PostgreSQL job metadata.
4. Implement Next.js UI, signed media downloads, auth, usage metering, and billing.
5. Add ClipCaptionAI-derived features only after verifying licenses and compatibility.
6. Run end-to-end tests against actual generated videos; no GitHub Actions.

## Security

The current scaffold is development-only. It lacks authentication, quotas, distributed scheduling, upload handling, and signed output delivery.
