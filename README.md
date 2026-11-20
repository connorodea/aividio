# clip-machine + Grok-style Clip Bot

Turn long recordings (podcasts, interviews, talks, streams) or YouTube links into **vertical 9:16 (1080×1920) short clips** with word-by-word animated captions, smart speaker/split-screen framing, virality scoring, QA guardrails, and a **draft-first review queue**.

Preserves the original manual quote-card clipper (`clipmaker.py`, `POST /clips`, MCP `create_clip`) while adding the full multi-bot **Clip Bot** engine (`clipbot/`, `clipbot_cli.py`, `/v1/clipbot/*`, Web Studio Dashboard, MCP tools, and ACP mode).

## Guardrails (Default Behavior)

- **Verbatim grounding**: Quotes, words, speaker labels, and timestamps come strictly from the ASR word stream—never invented.
- **Sentence-aligned 20–90s single-idea clips**: Cuts snap cleanly to sentence starts and terminal punctuation.
- **Draft-only by default**: Clips always land in `status="draft"`; source recordings are never deleted and clips are never auto-published without explicit approval.

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
# Optional local ASR (zero per-minute cost):
# .venv/bin/pip install faster-whisper
```

Requires `ffmpeg`, `ffprobe`, and `yt-dlp` on `PATH`.
Set `DEEPGRAM_API_KEY` for Deepgram Nova-3 word-timed transcription + diarization, or use local `faster-whisper`.

## Usage — Clip Bot CLI

```bash
# 1. Run full multi-bot pipeline on a YouTube URL or local recording
.venv/bin/python clipbot_cli.py run "https://youtu.be/VIDEO_ID" \
  --asr auto --layout auto --caption-style pop --min-seconds 20 --max-seconds 90

# 2. List, trim, approve, and hand off drafts (Notion or signed Webhook)
.venv/bin/python clipbot_cli.py drafts --status draft
.venv/bin/python clipbot_cli.py trim <draft_id> --start 12.4 --end 48.9
.venv/bin/python clipbot_cli.py review <draft_id> approved
.venv/bin/python clipbot_cli.py handoff <draft_id> --target notion --notion-db <db_id>

# 3. 24/7 Watchlists & Routines
.venv/bin/python clipbot_cli.py watchlists add --name "Founder Cast" --type podcast_rss --url "https://..."
.venv/bin/python clipbot_cli.py watchlists poll
.venv/bin/python clipbot_cli.py watchlists daemon --tick-seconds 60

# 4. Launch Web Studio Dashboard + HTTP API on http://127.0.0.1:8000
.venv/bin/python clipbot_cli.py serve --port 8000
```

## Usage — Legacy Quote-Card CLI

```bash
.venv/bin/python clipmaker.py \
  --url "https://youtu.be/VIDEO_ID" \
  --start 0:12 --end 0:33 \
  --hashtags "#Entrepreneurship #Leadership #StartupLife" \
  --quote "Anyone who wants to make more than they take, has my respect" \
  --highlight respect \
  --output out.mp4
```

## MCP & ACP

- **MCP (`mcp_server.py`)**: Exposes `create_clip`, `clipbot_run`, `clipbot_list_drafts`, `clipbot_review_draft`, `clipbot_trim_draft`, `clipbot_handoff_draft`, and `clipbot_manage_watchlist`.
- **ACP (`acp_agent.py`)**: Supports both legacy manual prompts and `mode: clipbot` (`source: ...`, `asr: auto`, `layout: auto`, `caption_style: pop`).
