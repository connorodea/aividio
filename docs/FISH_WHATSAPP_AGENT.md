# Fish Audio WhatsApp Voice Agent for FilmFusion

FilmFusion integrates with [Fish Audio Voice Agents](https://docs.fish.audio/agents/quickstart) and
[WhatsApp Business Calling](https://docs.fish.audio/agents/telephony/whatsapp) so you can call your WhatsApp Business
number (or open a web voice session) and talk to the **FilmFusion Studio Agent** to:

- **Research topics & medical/peptide subjects** (`POST /v1/research` — PubMed, ClinicalTrials.gov, OpenFDA, DailyMed, and script synthesis)
- **Write narration scripts & multi-scene drafts** (`POST /v1/scripts`, `POST /v1/drafts`)
- **Render 9:16 vertical narrated & captioned videos** (`POST /v1/jobs`, `POST /v1/drafts/{draft_id}/render`)
- **Check video render status & browse templates** (`GET /v1/jobs`, `GET /v1/jobs/{job_id}`, `GET /v1/templates`)

---

## 1. Environment Variables

Configure these variables in `.env`:

```bash
# Fish Audio API key (from https://fish.audio/app/api-keys/)
VS_FISH_API_KEY=your_fish_audio_api_key

# Voice and TTS model used by the Fish Audio Voice Agent
VS_FISH_AUDIO_VOICE=bf322df2096a46f18c579d0baa36f41d
VS_FISH_AUDIO_TTS_MODEL=drama-3

# Optional: pinned Fish Audio agent ID and HMAC secret for inbound/post-call webhooks
VS_FISH_AGENT_ID=
VS_FISH_WEBHOOK_SECRET=
```

The webhook endpoints fail closed: until `VS_FISH_WEBHOOK_SECRET` is set they answer `503`, and unsigned or wrongly
signed requests get `401`. `VS_ENV=production` refuses to start when `VS_FISH_API_KEY` is set without this secret.
Set the same value as the `secret` on the agent's `conversation_init` and `post_call` webhooks (the provisioner does this
when you pass the secret).

---

## 2. Provisioning & Updating the Voice Agent

Run the built-in CLI provisioner to create or update the **FilmFusion Studio Agent**, register all 9 FilmFusion webhook
tools (including the unified `studio_action` gateway covering all 32 Studio capabilities) on Fish Audio, publish a live
numbered version, and bind any connected WhatsApp Business number:

```bash
uv run video-studio fish-agent setup \
  --studio-url https://studio.medicalrxlab.com \
  --studio-api-key "$VS_API_KEY"
```

For local live preview over Connor O'Dea's Cloudflare account (`cpodea5@gmail.com` / `CLOUDFLARE_CO_*`), route a named
Cloudflare Tunnel (`filmfusion-fish-preview`) on `https://fish-preview.medicalrxlab.com` to `http://127.0.0.1:8000`,
point `--studio-url https://fish-preview.medicalrxlab.com`, and open `http://127.0.0.1:8000/fish-agent/preview` (or
`https://fish-preview.medicalrxlab.com/fish-agent/preview`).

Check the current status of the agent, its webhook tools, and connected WhatsApp numbers at any time:

```bash
uv run video-studio fish-agent status
```

---

## 3. Connecting Your WhatsApp Business Number (Meta -> Fish Audio)

Fish Audio connects directly to your Meta WhatsApp Business Account (WABA) with zero Fish Audio telephony rental or
per-minute carrier fees.

### Step 1: Import your WhatsApp Business credentials in the Fish Audio Console
1. Open the Fish Audio Console and go to **Phone numbers -> Add number -> Import third party -> WhatsApp Business**.
2. Enter your Meta credentials:
   - **Label**: `FilmFusion WhatsApp Studio`
   - **Display phone number**: Your WhatsApp Business number in E.164 format (e.g. `+14155550100`)
   - **Meta App ID** & **Meta App Secret**: From your Meta App's **App settings -> Basic**
   - **WhatsApp Phone Number ID** & **WhatsApp Business Account ID (WABA ID)**: From **WhatsApp -> API Setup**
   - **Access token**: A permanent System User token with `whatsapp_business_management` and `whatsapp_business_messaging` permissions
3. Click **Import** and copy the **Webhook Verify Token** shown once.

### Step 2: Point your Meta App's `calls` webhook to Fish Audio
1. In the Meta App Dashboard, open **WhatsApp -> Configuration -> Webhook**.
2. Set:
   - **Callback URL**: `https://api.fish.audio/webhooks/whatsapp`
   - **Verify token**: Paste the verify token copied from Fish Audio
3. Click **Verify and save**, then under **Webhook fields** subscribe to **`calls`**.
4. Ensure **Voice calling** is enabled on your WhatsApp Business number in WhatsApp Manager.

### Step 3: Bind the WhatsApp number to the FilmFusion Studio Agent
Once imported, bind the WhatsApp number either by re-running `setup` (which auto-binds the first WhatsApp number) or
explicitly with `bind-whatsapp`:

```bash
uv run video-studio fish-agent bind-whatsapp <phone_number_id>
```

---

## 4. Endpoints Provided by FilmFusion

| Endpoint | Purpose |
|---|---|
| `POST /v1/research` | Voice-friendly topic & medical research endpoint invoked by the `research_topic` webhook tool |
| `POST /v1/fish-agent/action` | Unified Studio tool gateway (`studio_action`) dispatching any of the 32 Studio capabilities (`confirm: true` required for destructive/schedule actions) |
| `POST /v1/fish-agent/session` | Mints a short-lived Fish Audio LiveKit WebRTC `SessionToken` for authenticated browser voice sessions without exposing `VS_FISH_API_KEY` |
| `GET /v1/fish-agent/status` | Returns configured Fish Audio agent metadata and available Studio voice actions |
| `GET /fish-agent/preview` | Live browser Voice & Studio Preview UI (microphone session + live rendered video/draft feed) |
| `POST /v1/fish-agent/webhooks/inbound` | Pre-call `call.inbound` webhook returning `dynamic_variables` (`caller_number`, `channel`, `studio_name`) |
| `POST /v1/fish-agent/webhooks/events` | Post-call `call.ended` / `call.analyzed` webhook with `X-Fish-Webhook-Signature` HMAC-SHA256 verification and `event_id` deduplication |
