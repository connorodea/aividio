# Voicebox: narrate with your own voices

[Voicebox](https://github.com/jamiepine/voicebox) (MIT) is an open-source voice studio: preset voices, voice
cloning from a short sample, and designed voices, on several engines (Kokoro, Qwen3-TTS, Chatterbox and others).
Video Studio can narrate your videos with the voice profiles on **your own** Voicebox server.

Video Studio does not host Voicebox. You run it (on your computer, a GPU box, or a cloud VM) and connect it to your
account. Your voice samples and cloned voices stay on your server; Video Studio only sends it the script text and
downloads the speech.

Integrated against Voicebox commit `8af7efe` (version 0.6.0), over its REST API only.

There are two ways to connect it. Pick one in **Settings → Integrations → Voicebox**:

| Mode | Who calls Voicebox | What you need | Best for |
|---|---|---|---|
| **On this computer** | Your browser, at `http://127.0.0.1:17493` | Voicebox running on the computer you use the dashboard on, started with `VOICEBOX_CORS_ORIGINS` | Most people: nothing is exposed to the internet |
| **On a server (https)** | Our worker, over the internet | A public https URL (tunnel or server) | Batches, the API and CLI, jobs that run while your computer is off |

# Mode 1: On this computer (browser relay)

Your browser does the Voicebox work; our server never sees your Voicebox address:

1. Our server writes the script (`POST /v1/scripts`; your own script is used as written).
2. Your browser sends the script to your Voicebox (`POST /generate`, then `GET /history/{id}` until it is done,
   then `GET /audio/{id}`).
3. Your browser uploads the speech as a voiceover (`POST /v1/uploads`, an audio file).
4. Your browser starts the job with `voiceover_upload_id` (`POST /v1/jobs`). Captions are timed from the
   voiceover's words, as for any uploaded voiceover.

The address is saved in this browser only (localStorage), never in your account. Keep the page open until the
video has started; after that the job runs on our server like any other.

## Start Voicebox so this site may call it

Browsers block a page from reading another site's answers unless that site allows it (CORS). Voicebox allows only
its own app by default. Add the dashboard's address (shown in Settings, for example `https://studio.example.com`):

```bash
# Voicebox from source (backend)
VOICEBOX_CORS_ORIGINS=https://studio.example.com python -m backend.main --host 127.0.0.1 --port 17493
# Docker
docker run ... -e VOICEBOX_CORS_ORIGINS=https://studio.example.com -p 127.0.0.1:17493:17493 ...
```

Several origins are separated by commas. Keep Voicebox on `127.0.0.1` (not `0.0.0.0`) so other machines on your
network cannot use it.

## Connect and test

**Settings → Integrations → Voicebox → On this computer**: keep `http://127.0.0.1:17493` (or your port), then
**Save and test**. Your browser calls `/health` and `/profiles`. A failure says which part failed:

| Message | Cause | Fix |
|---|---|---|
| Voicebox unreachable | Nothing answers at that address, or the browser was not allowed to reach your local network | Start Voicebox; check the port; allow the local-network prompt (below) |
| Blocked by CORS | Voicebox answered but does not allow this site | Restart Voicebox with `VOICEBOX_CORS_ORIGINS=<dashboard address>` |
| Bad response | Another program answers on that port | Check the port |
| No answer in time | Voicebox is busy (for example loading a model) | Wait, then test again |

Only `127.0.0.1` and `localhost` are accepted: the dashboard's Content-Security-Policy allows the browser to
connect to this computer's loopback and nothing else, and an https page may call plain `http://` only there. For
Voicebox on another machine, use Mode 2.

## Browser notes

- **Chrome and Edge** (recommended): the first time an https site calls your computer, Chrome asks to let the site
  "access other apps and services on this device" / "devices on your local network". Click **Allow**. If you
  clicked Block, open the site settings (the icon left of the address bar) and set *Local network access* to
  Allow, then reload.
- **Firefox**: treats `http://127.0.0.1` as secure, so calls from an https page are allowed; newer versions can
  also ask for local-network permission. Allow it. (Not tested for this release.)
- **Safari**: older versions block plain `http://` from an https page even to `127.0.0.1` (mixed content), and
  the test then says *Voicebox unreachable*. If that happens, use Chrome, Edge or Firefox, or Mode 2. (Not tested
  for this release.)

Tested with Chrome against a real Voicebox 0.6.0 and a fake one (web/e2e/voicebox-local.spec.ts).

## Create a video

Your local voices appear in the voice picker under **On this computer**, with a preview (made by your Voicebox in
the browser). Pick one and **Generate video**. The render panel shows each step: write the script, make the
voiceover, upload it, start the video. **Cancel** stops before the video starts. Speed is set by your Voicebox,
so the speed slider is off for these voices.

Limits are those of a voiceover upload (docs/API.md `POST /v1/uploads` and `voiceover_upload_id`): at most 150 MB,
and the speech plus the template's closing hold must fit your plan's video length. A medical topic or script is
refused at the script step, because a voiceover is not fact-checked.

# Mode 2: On a server (https)

The rest of this guide is this mode: our worker calls your Voicebox at a public https address.

## 1. Run Voicebox

Follow the Voicebox README. The two common ways:

- **Desktop app** (macOS, Windows, Linux). Its API server listens on `http://localhost:17493`.
- **Docker**: `docker compose up -d` in a clone of the Voicebox repository. Same port.

Create at least one voice profile in Voicebox (a preset voice, a clone, or a designed voice), and generate one
line in the Voicebox app so its engine model is downloaded. The first narration on a fresh install otherwise waits
for that download.

## 2. Give it a public https address

The Video Studio worker calls your Voicebox over the internet, so it needs a public **https** URL. Video Studio
refuses `http://`, `localhost`, and private or internal addresses (10.x, 192.168.x, 172.16–31.x, 127.x, link-local,
cloud metadata), both when you save the URL and on every request.

The quickest way is a Cloudflare tunnel (free, no account needed for a temporary URL):

```bash
cloudflared tunnel --url http://localhost:17493
# prints https://<random-words>.trycloudflare.com
```

A temporary `trycloudflare.com` URL changes each time the tunnel restarts; for a fixed address use a named
Cloudflare tunnel, Tailscale Funnel, or a reverse proxy with a TLS certificate on a server you own.

Voicebox has no login of its own. Anyone who knows the URL can use it, so:

- keep the URL private, and stop the tunnel when you do not need it; or
- put the tunnel behind an authenticating proxy that checks a bearer token (for example Cloudflare Access with a
  service token, or Caddy/nginx checking `Authorization: Bearer <token>`), and give Video Studio that token.

## 3. Connect it in Video Studio

Dashboard: **Settings → Integrations → Voicebox → On a server (https)**. Paste the https URL, and the token if your proxy needs one,
then **Save** and **Test connection**. The test calls `/health` and lists your profiles.

API:

```bash
curl -s -X PUT -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"base_url": "https://<random-words>.trycloudflare.com"}' "$BASE/v1/integrations/voicebox"
curl -s -X POST -H "Authorization: Bearer $KEY" "$BASE/v1/integrations/voicebox/test"
```

The token is encrypted at rest and is never shown again. To change it, save it again; to remove it, save `null`.

## 4. Pick a Voicebox voice

Your profiles appear in the voice picker under **Voicebox**, with a preview button, and in `GET /v1/voices` with
ids `voicebox:<profile id>`. Use one like any other voice:

```bash
curl -s -X POST -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"topic": "How tides work", "voice": "voicebox:<profile id>"}' "$BASE/v1/jobs"
```

`speed` (0.7–1.3) changes the tempo of the Voicebox audio. Each sentence is one Voicebox generation, in the
profile's language.

## What happens when something is wrong

A job that chose a Voicebox voice never falls back to another voice. If the voice cannot be used, the job fails
with a message that names your Voicebox host (never the token):

| Problem | Result |
|---|---|
| No connection saved, or the profile is not on your server | `POST /v1/jobs` answers `422` |
| Voicebox unreachable when you create the job | `503` |
| Voicebox goes down while the job runs, times out, or answers 429/5xx | The job is retried, then fails |
| Token refused (401/403), profile deleted, generation failed, audio cannot be decoded | The job fails at once |

## Limits

| Setting | Default | Meaning |
|---|---|---|
| `VS_VOICEBOX_CONNECT_TIMEOUT_S` | 5 | TCP/TLS connect timeout per request |
| `VS_VOICEBOX_READ_TIMEOUT_S` | 30 | Read timeout per request |
| `VS_VOICEBOX_GENERATION_TIMEOUT_S` | 300 | Longest wait for one sentence to finish generating |
| `VS_VOICEBOX_PROFILE_CACHE_S` | 60 | How long a tenant's profile list is cached |

Response bodies are capped at 2 MB (JSON) and 50 MB (audio). At most 3 redirects are followed; each target is
checked like the saved URL, and the token is sent only to the saved host.

## How the network guard works

This guard applies to Mode 2 only. In Mode 1 our server makes no request to your Voicebox.


The worker shares a network with the database and the queue, so a user-supplied URL is a server-side request
forgery risk. For every request the worker resolves the host once, refuses it if any answer is not a public
address, and connects to that checked address (TLS still verifies the certificate for the host name). A DNS
answer that changes between the check and the connection (DNS rebinding) therefore cannot reach an internal host.
Code: `src/video_studio/providers/voicebox.py`, `src/video_studio/providers/netguard.py`; tests:
`tests/test_voicebox.py`.
