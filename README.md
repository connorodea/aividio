# clip-machine

Turn a YouTube interview clip into a vertical (1080x1920) quote-post video:
hashtag bar + quote box with one highlighted keyword, burned onto a cropped
clip. Built for the "faceless clip page" content format (find footage,
re-cut, add a hook + hashtags, post).

## Setup

```
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

Also requires `yt-dlp` and `ffmpeg` on PATH (system-installed, not in the venv).

## Usage — CLI

```
.venv/bin/python clipmaker.py \
  --url "https://youtu.be/VIDEO_ID" \
  --start 0:12 --end 0:33 \
  --hashtags "#Entrepreneurship #Leadership #StartupLife" \
  --quote "Anyone who wants to make more than they take, has my respect" \
  --highlight respect \
  --output out.mp4
```

## Usage — HTTP API

```
.venv/bin/uvicorn api:app
```

- `POST /clips` — JSON body `{url, start, end, hashtags, quote, highlight}` → `{job_id}`
- `GET /clips/{job_id}` — poll status (`queued`/`running`/`done`/`failed`)
- `GET /clips/{job_id}/download` — fetch the mp4 once `done`

## Usage — MCP

Registered as `clip-machine` in Claude Code's user-scope MCP config
(`claude mcp list`). Exposes one tool, `create_clip`, same fields as
above. Any agentic system that speaks MCP can call it directly.

Also available as a Claude Code skill: `~/.claude/skills/clip-machine/`.

## Legal note

Fair use for redistributing whole interview segments is a case-by-case
defense, not a guarantee — platforms can still strike/claim even when the
legal argument is reasonable. Use at your own risk.
