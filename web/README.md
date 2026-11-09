# Video Studio Dashboard

Next.js 15 (App Router, TypeScript) dashboard for the Video Studio API.

## Run

1. Install and build:

```bash
cd web
npm install
```

2. Set `VS_API_URL` (server-side env, e.g. in `.env.local` or your process
environment) to the Python API base URL, default `http://localhost:8000`.

3. Development:

```bash
npm run dev        # http://localhost:3000
```

Production:

```bash
npm run build
npm start
```

Quality:

```bash
npm run lint
npm run typecheck
```

## Auth

- Visit `/login` and paste an API key; `POST /api/auth` stores it in an
  httpOnly, `SameSite=Strict`, Secure-in-production cookie named `vs_key`.
- The key is never exposed to client JavaScript: middleware redirects
  unauthenticated users to `/login`, and every API call runs server-side
  (route handlers / server components) forwarding `Authorization: Bearer`.
- `/logout` clears the cookie.

## Pages

- `/` — jobs table (status badge, progress bar, topic, created) polling every
  2 s, plus a create-job form (topic 3-500 chars, API errors surfaced).
- `/jobs/[id]` — live progress/stage/detail while running, cancel button while
  queued/running, and on success a `<video controls>` player for the signed
  `output.mp4` plus download links for `captions.srt` and `timeline.json`
  (signed URLs fetched server-side from `/v1/jobs/{id}/files`).

- `/agent` — chat with the agent, allow destructive tools per conversation, and read the run history. Calls reach the
  API through `/api/agent/*`, which forwards only the agent's own routes. See `docs/AGENT.md`.

## End-to-end tests (Playwright)

Needs the API stack and this dashboard running (`docker compose up -d --wait`, then `pnpm build && pnpm start -p 3100`)
and an API key for a tenant on a plan that allows a few parallel jobs:

```bash
E2E_CHANNEL=chrome E2E_API_KEY=vs_... pnpm e2e
```

`E2E_CHANNEL=chrome` uses the installed Chrome; drop it to use Playwright's bundled browser
(`npx playwright install chromium`). `E2E_BASE_URL` overrides `http://localhost:3100`.

`e2e/agent_schedules.spec.ts` also needs a real worker with `VS_AGENT_CONTINUOUS_MIN_DELAY_SECONDS=60`, on the same scripted
model, to produce a past run.

`e2e/agent.spec.ts` needs `E2E_AGENT=on` with the API started from `e2e/agent_fake_model.py` (real agent code, scripted
model, no call leaves the machine), or `E2E_AGENT=off` with a new tenant on an API whose agent is off. `e2e/agent_follow.spec.ts`
uses the same server: its scripted slow run shows the steps, Stop and adding words during a run.

An unknown job link answers 404 through a rewrite in `proxy.ts`. `next dev -H 127.0.0.1` cannot serve that rewrite and
answers 500, because Next rewrites to `localhost` and proxies it. Use the production server on `0.0.0.0` (as in the
Dockerfile) to test it.
