# Voicebox: narrate with your own voices

[Voicebox](https://github.com/jamiepine/voicebox) (MIT) is an open-source voice studio: preset voices, voice
cloning from a short sample, and designed voices, on several engines (Kokoro, Qwen3-TTS, Chatterbox and others).
Video Studio can narrate your videos with the voice profiles on **your own** Voicebox server.

Video Studio does not host Voicebox. You run it (on your computer, a GPU box, or a cloud VM) and connect it to your
account. Your voice samples and cloned voices stay on your server; Video Studio only sends it the script text and
downloads the speech.

Integrated against Voicebox commit `8af7efe` (version 0.6.0), over its REST API only.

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

Dashboard: **Settings → Integrations → Voicebox**. Paste the https URL, and the token if your proxy needs one,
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

The worker shares a network with the database and the queue, so a user-supplied URL is a server-side request
forgery risk. For every request the worker resolves the host once, refuses it if any answer is not a public
address, and connects to that checked address (TLS still verifies the certificate for the host name). A DNS
answer that changes between the check and the connection (DNS rebinding) therefore cannot reach an internal host.
Code: `src/video_studio/providers/voicebox.py`, `src/video_studio/providers/netguard.py`; tests:
`tests/test_voicebox.py`.
