# Video Studio Automation Integrations (Local Artifacts)

This directory holds the MIT-licensed, schema-validated connector packages and app definitions for **n8n**, **Make**, and **Zapier** (`VS-09-003`):

- `n8n/` — Free MIT n8n community node package (`n8n-nodes-video-studio`):
  - `package.json`
  - `videoStudioApi.credentials.json` (Bearer API key auth + optional webhook signing secret)
  - `VideoStudio.node.json` (`job:create`, `job:get`, `job:listFiles`)
  - `VideoStudioTrigger.node.json` (signed REST Hook trigger on `/v1/webhooks/subscriptions`)
- `make/make-custom-app.json` — Make custom app manifest (`createJob`, `getJob`, `listTemplates`/`listVoices` RPCs, instant `jobFinished` webhook)
- `zapier/zapier-app-definition.json` — Zapier Platform app definition (`creates.create_job`, `triggers.job_finished` hook trigger with `performSubscribe`, `performUnsubscribe`, `perform`, and `performList` fallback)

All files are generated from `video_studio.automation_connectors` and verified against `templates.TEMPLATES` and `voices.py`. You can also export server-specific manifests at runtime via:

```bash
video-studio integrations export n8n --base-url https://your-host.example.com -o ./n8n-pkg
video-studio integrations export make --base-url https://your-host.example.com -o ./make-custom-app.json
video-studio integrations export zapier --base-url https://your-host.example.com -o ./zapier-app-definition.json
```

> **Note:** Marketplace publication to npm / n8n community registry, Make Apps, and the Zapier Integration Directory requires explicit owner approval and is not executed automatically.
