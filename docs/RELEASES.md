# Aividio versions, updates and recovery

Aividio uses one repository (`connorodea/aividio`) and semantic versions (`X.Y.Z`). A source change is integrated
through a reviewed PR. A release is an annotated `vX.Y.Z` Git tag plus a GitHub Release in that same repository.
GitHub Actions stay disabled. Creating a release does not deploy the VPS.

## Release record

Every release has change notes, a wheel, a source distribution and `release-manifest.json`. The manifest binds:

- The exact source commit and matching Python/CLI/dashboard versions.
- SHA-256 hashes of `uv.lock`, `web/pnpm-lock.yaml`, Python version, Brewfile and production compose definition.
- Database migration heads.
- Each downloadable artifact's name, byte size and SHA-256.

An optional signed/notarized Mac DMG is built with `--mac`. The app checks this repository for updates and opens the
release page. Its existing bundle ID stays stable so the rename preserves saved settings. Releases without a DMG
provide source and Python packages only. Do not advertise those as Mac installer updates.

Never move a release tag, replace a published artifact, reuse a version number or prune retained rollback images.
Make a new patch release for a correction. Keep the external release directory and verified database backups.

## Prepare and publish

1. On a task branch, update `pyproject.toml`, `src/video_studio/__init__.py` and `web/package.json` together.
2. Run `uv lock`, update the changelog and record any migration or compatibility changes in the release notes.
3. Pass the full local gate and review/integrate the PR. Fast-forward the clean canonical `main` checkout.
4. Inspect the read-only release plan, then build/upload a draft:

```bash
scripts/release.sh plan 0.7.0
AIVIDIO_RELEASE_DIR=/Volumes/GDriveODEA/aividio-releases \
  scripts/release.sh publish 0.7.0 --notes-file /path/to/release-notes.md
# Add --mac only with a working Apple signing identity and notary profile.
```

Publishing checks the clean, synchronized `main`, runs the full gate again, builds the packages, verifies artifact
hashes and checks the packaged dashboard assets, server deployment files and migrations against the release
commit before pushing the tag and uploading a draft. Download the draft assets into one directory.
From an Aividio checkout containing that commit, run
`python scripts/release_manifest.py verify /path/to/release-manifest.json --source-root .`. This checks the
wheel and source archive are present. It checks file contents and executable bits under `web/public`, `deploy/server`
and `migrations`, plus `alembic.ini`. The default source root is the checkout containing the script.
Publish the draft when the full review passes.
A failure never replaces an existing release. If upload failed after the tag was pushed, the tag can be reused only
when it already names the exact same source commit. Use a new empty external artifact directory for that retry.

## Local update or return to a prior version

Keep one source checkout at `~/Developer/aividio`. Finish or commit local changes before switching source versions.
Fetch tags, inspect the selected tag and release notes, then use `git switch --detach vX.Y.Z` in that same folder.
Run `uv sync --locked --all-extras` and `pnpm --dir web install --frozen-lockfile`, then
`uv run --no-sync aividio doctor --local`. Stop any running local service before changing its source or dependencies.
Use `git switch main` to return to current development. No reset, clean or deletion is part of this process.

Configuration, media and database volumes stay outside source version changes. Source rollback does not undo database
migrations. A version can use an existing database only if its schema is supported. An older app also needs a compatible
server; returning to an old DMG does not roll back the server it connects to.

## Server update and rollback

A production change requires the separate server preview and owner approval. Do not run a server change as a side
effect of a source release. Build/load both `video-studio-api:X.Y.Z` and `video-studio-web:X.Y.Z` from the release's
exact source commit. Preserve these compatibility image names and `/opt/video-studio` so data paths do not move.
Install the reviewed deployment/backup scripts and the release's compose file through the approved deployment plan.
The deployer uses Python 3 to read the resolved Compose configuration and the pending upgrade record.

The deployment script retains image IDs, `compose.prod.X.Y.Z.yaml`, `schema.X.Y.Z`, `CURRENT_TAG`, `PREVIOUS_TAG` and
an append-only deployment history. Before changing an existing version, it requires the verified backup script.
The first activation saves the SHA-256 digest of the Compose file in `compose.prod.X.Y.Z.yaml.sha256`.
Each update and manual rollback verifies the current snapshot before any Compose command, including the
database schema check. The script checks the versioned file again at each use, including automatic recovery.
A missing file, missing digest or mismatch stops the operation. A healthy update records the new version.

On the first approved upgrade from a pre-records server such as 0.6.0, keep its saved versioned Compose file and
the running containers. With no prior retention records, the deployer compares the saved Compose configuration
with the live PostgreSQL data mount and the API and worker media mounts. The mount type, source, destination and
write access must match. It hashes the saved file, checks the tagged API and web image IDs against the running
containers and records the live database revision. It logs the adoption in `deployment-history.log` and runs the verified backup
before starting the new version or migrating. A stopped or mismatched container, an incomplete record set, or a
missing record after adoption stops the upgrade. A server with retention records also needs its deployment history.
Preserve these files together for recovery. If `CURRENT_TAG` is missing or empty and the host has deployment
records, a PostgreSQL container or a PostgreSQL volume, recover the marker before retrying.

After a verified backup, an upgrade writes `PENDING_UPGRADE` before starting the target services. This JSON file
records the previous and target tags and the original schema. After the migration command returns, the deployer
records the observed schema even if migration failed. If migration, startup or health checks fail, correct the
fault and retry the same tag. The live schema must match the recorded original or post-migration schema.
Each retry takes another uniquely named, verified backup. Keep the original pre-migration dump. A healthy
activation records the tag and schema, appends the deployment history and then removes `PENDING_UPGRADE`.

```bash
# On the VPS, only after the production preview and approval:
/opt/video-studio/vs-deploy.sh 0.8.0
/opt/video-studio/vs-deploy.sh --rollback 0.7.0
```

Use the actual previous version number for the second command. Manual rollback skips migrations and requires the
live database revision to match the retained target. Automatic rollback after a failed health check has the same
schema restriction. No database downgrade, data deletion or backup pruning is automatic.

If rollback would cross schema revisions, preserve both versions. Restore the verified pre-update dump to a **separate**
database, inspect it, and plan the application/database switch with the owner. Retain the live database. A dump made
while writes continue does not guarantee zero data loss; reconcile writes after the backup before switching.

## Tests

`tests/test_release_control.py` checks source/version binding, artifact tampering/path traversal, version activation,
manual rollback without migrations, failed-health recovery, blocked cross-schema rollback, backup requirements and
immutable compose snapshots. These are isolated local tests; they do not prove a production deployment occurred.
