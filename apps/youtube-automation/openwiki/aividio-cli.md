# aividio CLI

> Reflects `be342ae`

Single entry point `aividio/cli/app.py` (installed as both `aividio` and
`filmfusion`; `pyproject.toml [project.scripts]`). Typer + Rich, rich-markup
help text, shared design system in `cli/theme.py` (`LOGO`, `header`, `kbd`,
`styled_table`, `status_badge`, `pipeline_progress`, `spinner`).

## Command groups

`generate` (scripts, voiceovers, thumbnails, blog→video) · `youtube` (OAuth,
upload, schedule) · `flywheel` (repurpose to IG/TikTok/FB/X) · `channel` ·
`job` · `batch` (topics/CSV/RSS) · `content` (calendars, trending, series) ·
`effects` (zoom, silence removal, B-roll, clips) · `audio` · `agent` (Claude
orchestrator) · `browser` (Jev agent) · `serve` (web dashboard) · `production`
(FilmFusion reference pipeline) · `worker` (job worker) · `shell`
(`cli/app.py:30-53`).

## The production group (canonical flow)

Wraps the root pipeline instead of duplicating it — it locates the workspace,
normalizes `AIVIDIO_*` env names onto the legacy keys, prefers the workspace's
own venv Python, and shells out (`cli/production.py:32-103`):

```bash
filmfusion production doctor                              # env/deps/secrets audit
filmfusion production analyze "<youtube-url>"             # → specs/<id>.json + storyboard
filmfusion production bootstrap "<url>" --slug s --name "N" --niche "n"
filmfusion production run channels/<slug>/config.yml --topic "..." --provider fireworks
filmfusion production batch --status active
```

`--provider` accepts `claude` (default), `openrouter`, or `fireworks`
(`cli/production.py:347-354`).

## Interactive shell (`cli/shell.py`)

Typing `aividio` / `filmfusion` with no args on a TTY drops into a REPL —
no inline flags needed:

- Full command lines (`production doctor`), a numbered `menu` walker that
  drills groups and **prompts for required arguments interactively**
  (`prompt_command_args`, `cli/shell.py:123-148`), `help <cmd>`, `clear`,
  `exit/quit/q`, tab completion + history (`~/.aividio_history`).
- Welcome panel prints a command overview table (group, purpose, subcommand
  count) + keyboard hints (`cli/shell.py:_print_welcome`).
- `AIVIDIO_NO_SHELL=1` restores banner-only behavior; `aividio shell` forces
  the REPL anywhere.

Implementation note: typer vendors its own click (`typer._click`), so the shell
walks `typer.core.TyperGroup` / `TyperCommand` / `TyperArgument` / `TyperOption`
objects and catches the vendored exception tree — standalone `click` is used
only for prompting (`cli/shell.py:24-47`).
