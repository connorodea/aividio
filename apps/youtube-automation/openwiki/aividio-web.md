# aividio web dashboard

> Reflects `be342ae`

FastAPI app factory `web/app.py:create_app()` — mounted at `serve start`
(`cli/server.py`), default port 8000 (configurable `--port`). JWT auth routes +
API v1 JSON API + Jinja2 dashboard. CORS allows the Next.js frontend origin
(`web/app.py:44-56`).

## Routes (`web/routes/`)

One router per area, HTML pages server-rendered with HTMX/AJAX islands:

| Router | Prefix | Notes |
| --- | --- | --- |
| `dashboard.py` | `/` | stat cards, active/queued jobs, recent videos, cost panel |
| `videos.py` | `/videos` | list / new form / detail; POST `/new` enqueues a job |
| `channels.py` | `/channels` | list / new / detail |
| `jobs.py` | `/jobs` | list + per-job progress (`/api/jobs/{id}/progress`) |
| `content.py` | `/content` | calendar, series, trending suggestions |
| `schedule.py` | `/schedule` | scheduling dashboard |
| `analytics.py` | `/analytics` | costs + performance |
| `notifications.py` | `/notifications` | center + unread badge |
| `voices.py` | `/voices` | voice library |
| `auth/routes.py` | `/auth` | register/login/refresh (JWT) |

API docs at `/docs` (FastAPI), not `/api/docs` — the nav links accordingly.

## Templates (`web/templates/`)

Jinja2, `base.html` shell + one dir per area. `templating.py` holds a
compatibility shim for the old `TemplateResponse(name, context)` call shape
(starlette ≥0.29 moved `request` positional) so ~20 call sites need no changes
(`web/templating.py:19-56`).

## Design system (`web/static/css/custom.css`)

OLED dark design system v2: deep-black bg with ambient emerald radial glow,
accent gradient `#10a37f → #34d399`, glass primitives (`.card`, `.btn-primary`,
`.btn-ghost`, `.chip`, `.field`, `.stat-value`, `.hairline-gradient`), Inter +
tabular numerals, focus rings, reduced-motion support. All 22 templates consume
the CSS tokens (`--surface`, `--text-muted`, ...) rather than hardcoded hex.
Responsive: off-canvas sidebar + hamburger under `lg:`; pages verified
overflow-free at 375/768/1440px (Playwright).

Tailwind CDN + HTMX 1.9 + Alpine 3 are loaded from CDNs in `base.html`.

## Gotchas

- Routes close their DB session in `finally:`; templates render lazily, so keep
  template context to plain loaded columns (avoid lazy ORM relationships).
- New templates must be created alongside new routes — the `/videos` pages once
  500'd site-wide for missing templates.
