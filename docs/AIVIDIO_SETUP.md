# Aividio setup and operation

## Project and commands

The canonical repository is `connorodea/aividio`. Connor's working folder is the real Mac directory
`/Users/connorodea/Developer/aividio`. Retired projects are preserved under the selected G-Drive's `archive/` folder.
Do not install Aividio from a retired FilmFusion, Video Studio, Vidmation, or YouTube automation checkout.

`aividio` is the public Python package and command. It runs the existing editing implementation in `video_studio`.
`vidmation`, `video-studio`, `video-studio-mcp`, `video-studio-creator`, and `clipsmachine` are compatibility commands from the same
distribution and environment. `aividio-mcp` and `aividio-creator` are the canonical MCP and creator commands.

## Install

From the repository root on macOS:

```bash
scripts/setup-dev.sh
uv run --all-extras aividio --help
uv run --all-extras aividio doctor --local
```

The setup script is idempotent. It uses:

| Layer | Manager | Declaration |
| --- | --- | --- |
| Python 3.13, runtime packages, development tools, optional feature packages | uv | `.python-version`, `pyproject.toml`, `uv.lock` |
| Node 24 and native media/development binaries | Homebrew Bundle | `Brewfile` |
| Dashboard packages | pnpm 10.33.1 | `web/package.json`, `web/pnpm-lock.yaml` |
| Headless rendering browser | Playwright through pnpm | browser revision bundled with the locked `@playwright/test` package |
| Large font assets | checksum-verified fetcher | font manifest and `scripts/fetch_fonts.py` |

Python sync uses `--locked --all-extras`. Web install uses `--frozen-lockfile`. No global `pip install`, copied
`site-packages`, or old project virtual environment is required. `UV_CACHE_DIR` and pnpm's store settings can place
download caches on an external drive without moving the application source. Never commit environments or caches.

Setup creates `.env` with private file permissions and generated local signing/Redis secrets only when `.env` does
not already exist. It never prints generated secret values and never overwrites an existing file or symlink.
The `VS_*` settings retain their established names for configuration compatibility.

Supported setup options are `--skip-system-tools`, `--skip-web`, and `--skip-fonts`. The first option requires native
dependencies to be installed already. Skipping a component does not verify that component's readiness.

## Services

For the full local API and worker, use the existing `compose.yaml`:

```bash
docker compose up -d --build --wait
```

Docker must be installed and running. The stack declares PostgreSQL, Redis, migrations, API and worker services.
The README also documents host PostgreSQL and Redis operation. Do not point development migrations at a production
database. Do not reuse production credentials to make a local readiness check pass.

The dashboard can run separately:

```bash
pnpm --dir web dev
```

Provider credentials, consented voice samples, licensed media/model weights, and publishing accounts are optional
capabilities. Package installation does not authorize provider spending or publishing. Configure the required
provider for a job in private local settings; do not copy account data or credentials from historical source.

## Verify

```bash
uv lock --check
uv run --all-extras aividio --version
uv run --all-extras aividio doctor --media
scripts/gate.sh --web
```

The full local gate remains the source integration bar. It checks lint, formatting, runtime licenses, migrations,
and the sharded test suite. `--web` adds dashboard lint, type checking and build. A playable render must also be
inspected for an editing change. Provider/live tests remain opt-in; missing credentials are not evidence that a
provider works. GitHub Actions remain disabled.

## Historical source

`apps/` contains consolidated related source. `legacy/automation-prototypes/SOURCE-MANIFEST.json` records additional
automation snapshots, source revisions, exclusions, and history archive names. Large reference media and private
runtime material stay in the protected G-Drive archive. Historical applications are not additional installed
backends and their dependency manifests do not control the Aividio environment.

Native features ported from earlier Aividio include caption presets, brand kits, local enhancement, post recipes,
channel presets, narration/media adapters, audio analysis and RMS mixing. Reuse new features through the canonical
API/CLI and current tests. Do not import arbitrary historical implementations into the running backend.

Package manager references: [uv locking and syncing](https://docs.astral.sh/uv/concepts/projects/sync/),
[uv project layout](https://docs.astral.sh/uv/concepts/projects/layout/),
[pnpm installation](https://pnpm.io/cli/install).

Use `doctor --local` for an account-free media check. `doctor --media` also checks the configured API and requires login.
See [release versions and recovery](RELEASES.md) for upgrades and rollbacks.
