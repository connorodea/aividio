"""MCP server (VS-07-009, extended for the video-editing API in docs/AGENT_API.md): lets an agent make and edit videos
through the HTTP API with the tenant's own API key.

It runs on the user's machine over stdio and holds no privileges of its own: it reads VS_API_URL and VS_API_KEY (or the
`video-studio login` config) and every call is an ordinary API request, so quotas and tenant isolation apply unchanged.
"""

import sys
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field

from video_studio.client import Client, ClientConfig, ClientError
from video_studio.usage import CREATIVE_RENDER_KIND


def _safe_download_target(folder: Path, file_name: str) -> Path:
    if file_name in {"", ".", ".."} or "/" in file_name or "\\" in file_name or Path(file_name).name != file_name:
        raise ValueError(f"unsafe download file name: {file_name!r}")
    root = folder.expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    dest = root / file_name
    if dest.is_symlink() or not dest.resolve().is_relative_to(root):
        raise ValueError(f"refusing to write outside destination folder: {file_name!r}")
    return dest


def _safe_save_path(save_to: str) -> Path:
    target = Path(save_to).expanduser()
    if target.is_symlink() or target.is_dir():
        raise ValueError(f"refusing to overwrite symlink or directory: {save_to}")
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


def build_server(client_factory: Callable[[], Client] | None = None):
    from mcp.server.fastmcp import FastMCP

    from video_studio.creative_batch_api import BatchInput
    from video_studio.creative_element_api import (
        MAX_REVISIONS_PER_TENANT,
        ElementCatalogEntry,
        ElementManifest,
        Revision,
        summarize_element,
    )
    from video_studio.creative_render_job import RenderRequest
    from video_studio.graphics.creative_spec import Identifier

    make_client = client_factory or (lambda: Client(ClientConfig.load()))
    server = FastMCP("video-studio")

    @server.tool()
    def create_job(
        topic: str,
        template: str = "bold",
        script: str | None = None,
        voice: str | None = None,
        speed: float | None = None,
        visuals: str | None = None,
        transition: str | None = None,
        effects: bool | None = None,
        webhook_url: str | None = None,
        preset_id: str | None = None,
        brand_kit_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict:
        """Queue one 9:16 narrated video about `topic`. Returns the job; poll job_status with its id.

        Counts against the account's quota. `script` narrates that text instead of writing one. See list_templates and
        list_voices for valid names. `preset_id` / `brand_kit_id` (see list_presets) fill in the options you leave out.
        `webhook_url` needs a signing secret (POST /v1/webhooks/secret). Reuse an
        `idempotency_key` to retry without making a second video."""
        return make_client().create_job(
            topic,
            idempotency_key=idempotency_key,
            template=template,
            script=script,
            voice=voice,
            speed=speed,
            visuals=visuals,
            transition=transition,
            effects=effects,
            webhook_url=webhook_url,
            preset_id=preset_id,
            brand_kit_id=brand_kit_id,
        )

    @server.tool()
    def job_status(job_id: str) -> dict:
        """One job: status (queued, running, succeeded, failed, cancelled), progress, error and result."""
        return make_client().job(job_id)

    @server.tool()
    def list_creative_elements(
        library_id: Identifier | None = None,
        offset: Annotated[int, Field(ge=0, le=MAX_REVISIONS_PER_TENANT)] = 0,
        limit: Annotated[int, Field(ge=1, le=50)] = 25,
    ) -> list[ElementCatalogEntry]:
        """Find saved design revisions in the creative library."""
        rows = make_client().creative_elements(library_id, offset=offset, limit=limit)
        return [ElementCatalogEntry.model_validate(row) for row in rows]

    @server.tool()
    def get_creative_element(library_id: Identifier, design_id: Identifier, revision: Revision) -> ElementCatalogEntry:
        """Read one pinned design revision and its variable types."""
        row = ElementManifest.model_validate(make_client().creative_element(library_id, design_id, revision))
        return ElementCatalogEntry.model_validate(summarize_element(row).model_dump())

    @server.tool()
    def estimate_creative_render(request: RenderRequest) -> dict:
        """Validate saved render inputs and report the output size, duration and quota time."""
        return make_client().estimate_creative_render(request.model_dump(mode="json"))

    @server.tool()
    def submit_creative_render(
        request: RenderRequest,
        idempotency_key: Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[!-~]+$")],
    ) -> dict:
        """Queue a PNG, JPEG or MP4 from a saved design revision. Uses workspace quota. Poll the returned job ID."""
        return make_client().submit_creative_render(request.model_dump(mode="json"), idempotency_key=idempotency_key)

    @server.tool()
    def submit_creative_batch(
        request: BatchInput, idempotency_key: Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[!-~]+$")]
    ) -> dict:
        """Queue one render per valid data row. Uses quota for each accepted row. Retry with the same key."""
        return make_client().submit_creative_batch(request.model_dump(mode="json"), idempotency_key=idempotency_key)

    @server.tool()
    def list_creative_batches(limit: Annotated[int, Field(ge=1, le=100)] = 20, before: str | None = None) -> list:
        """List saved batch receipts. Pass a creation timestamp to read older batches."""
        return make_client().creative_batches(limit=limit, before=before)

    @server.tool()
    def get_creative_batch(batch_id: UUID) -> dict:
        """Read the row statuses and job IDs for a creative render batch."""
        return make_client().creative_batch(str(batch_id))

    @server.tool()
    def cancel_creative_batch(batch_id: UUID) -> dict:
        """Cancel unfinished jobs in a creative render batch. Finished jobs keep their files."""
        return make_client().cancel_creative_batch(str(batch_id))

    @server.tool()
    def job_files(job_id: str) -> dict:
        """List finished job files. For creative renders, use download_job_files to save the listed files."""
        client = make_client()
        kind = client.job(job_id).get("kind")
        files = client.files(job_id)
        return {"files": sorted(files)} if kind == CREATIVE_RENDER_KIND else files

    @server.tool()
    def list_presets(kind: str | None = None) -> list:
        """Saved presets (production settings) and brand kits (a client's caption look). `kind` is "preset" or
        "brand_kit". Pass an id to create_job as preset_id or brand_kit_id."""
        return make_client().presets(kind)

    @server.tool()
    def create_preset(kind: str, name: str, config: dict) -> dict:
        """Save a preset (config keys: template, voice, speed, visuals, transition, effects, caption_style,
        caption_font, caption_emoji) or a brand_kit (caption_style, caption_font, caption_emoji, colors
        {primary, accent}, logo_url). Names are unique per kind."""
        return make_client().create_preset(kind, name, config)

    @server.tool()
    def delete_preset(preset_id: str) -> dict:
        """Delete a preset or brand kit. Jobs already made from it keep their values."""
        return make_client().delete_preset(preset_id)

    @server.tool()
    def list_templates() -> list:
        """The video templates this server offers."""
        return make_client().templates()

    @server.tool()
    def list_voices() -> list:
        """The narrator voices this account can use."""
        return make_client().voices()

    @server.tool()
    def suggest_clips(
        srt: str | None = None,
        segments: list[dict] | None = None,
        min_seconds: int = 20,
        max_seconds: int = 60,
        count: int = 5,
    ) -> dict:
        """Best short-clip windows of a long video's transcript (Magic Clips).

        Send the transcript as `srt` text or as `segments` ([{start_ms, end_ms, text}]), not both. Lengths are 15-300
        seconds. Each clip has start_ms, end_ms, a `title` and a `virality` score (0-100: total, shareability,
        hook_strength, story_quality, emotional_impact). Costs nothing; no video is made."""
        return make_client().suggest_clips(
            srt=srt, segments=segments, min_seconds=min_seconds, max_seconds=max_seconds, count=count
        )

    @server.tool()
    def list_assets() -> list:
        """The B-roll clips in this account's library (name, size, tags, license, author). Captioned videos match a
        clip's tags to the narration and use it before any stock footage."""
        return make_client().assets()

    @server.tool()
    def upload_asset(path: str, tags: str = "", license: str = "", author: str = "") -> dict:
        """Add a local video file (.mp4, .mov, .webm, .mkv) to the B-roll library. `tags` is comma-separated; the words
        in the file name count as tags too. `license` and `author` appear in the video's credits."""
        return make_client().upload_asset(Path(path), tags, license, author)

    @server.tool()
    def delete_asset(name: str) -> dict:
        """Remove a clip from the B-roll library by the name list_assets shows."""
        return make_client().delete_asset(name)

    # ---------- the studio: media, transcripts, word edits, output ----------

    def api(method: str, path: str, body: dict | None = None, params: dict | None = None):
        return make_client().studio(method, path, json=body, params=params)

    def project(project_id: str) -> str:
        return f"/v1/studio/projects/{project_id}"

    @server.tool()
    def upload_media(file_path: str, name: str | None = None, folder: str = "/") -> dict:
        """Send a video (mp4, mov, mkv, webm) or audio (wav, mp3, m4a) file from this computer and get its project.
        For files over 512 MB use the resumable `video-studio upload` command, then create_project."""
        path = Path(file_path).expanduser()
        if not path.is_file():
            raise ValueError(f"no file at {file_path}")
        return make_client().upload_media(path, name, folder)

    @server.tool()
    def import_media_from_url(
        url: str, filename: str | None = None, name: str | None = None, folder: str = "/"
    ) -> dict:
        """Have the server fetch a media file from a public https link. Returns a job; its result has project_id.
        Give `filename` (with extension) when the link has none. Links to private networks are refused."""
        body = {"url": url, "folder": folder, **{k: v for k, v in {"filename": filename, "name": name}.items() if v}}
        return api("POST", "/v1/studio/media/import", body)

    @server.tool()
    def create_project(
        upload_id: str | None = None, job_id: str | None = None, name: str | None = None, folder: str = "/"
    ) -> dict:
        """Make an editable project from a ready upload (after a resumable upload) or from a finished video job."""
        body = {
            k: v for k, v in {"upload_id": upload_id, "job_id": job_id, "name": name, "folder": folder}.items() if v
        }
        return api("POST", "/v1/studio/projects", body)

    @server.tool()
    def list_projects(
        folder: str | None = None, recursive: bool = False, query: str | None = None, limit: int = 20
    ) -> list:
        """Projects, newest first. `query` matches words in a name or a transcript; `folder` like /interviews."""
        params = {k: v for k, v in {"folder": folder, "q": query, "limit": limit}.items() if v is not None}
        return api("GET", "/v1/studio/projects", params={**params, "recursive": str(recursive).lower()})

    @server.tool()
    def list_folders() -> list:
        """The folders that hold projects, with how many each holds."""
        return api("GET", "/v1/studio/folders")

    @server.tool()
    def get_project(project_id: str) -> dict:
        """One project: status (needs_transcript or ready), length, edited length, word count, edits in force."""
        return api("GET", project(project_id))

    @server.tool()
    def update_project(project_id: str, name: str | None = None, folder: str | None = None) -> dict:
        """Rename a project or move it to another folder."""
        return api("PATCH", project(project_id), {k: v for k, v in {"name": name, "folder": folder}.items() if v})

    @server.tool()
    def delete_project(project_id: str) -> dict:
        """Delete a project with its transcript and edit history. The media itself stays."""
        return api("DELETE", project(project_id))

    @server.tool()
    def transcribe(project_id: str, model: str | None = None, language: str | None = None) -> dict:
        """Transcribe a project with word timings (a job: use wait_for_job). `model` is a size such as tiny, base,
        small or medium (with .en for English only); `language` is a two-letter code, detected if left out."""
        return api(
            "POST",
            project(project_id) + "/transcribe",
            {k: v for k, v in {"model": model, "language": language}.items() if v},
        )

    @server.tool()
    def get_transcript(
        project_id: str, format: Literal["json", "txt", "srt", "vtt"] = "json", edited: bool = False
    ) -> str:
        """The transcript. json lists numbered words with times; edit operations use those numbers. `edited` gives the
        words of the current cut, retimed."""
        return make_client().studio_text(
            project(project_id) + "/transcript", {"format": format, "edited": str(edited).lower()}
        )

    @server.tool()
    def edit_transcript(project_id: str, ops: list[dict], label: str | None = None) -> dict:
        """Edit the media by editing its words. `ops` is a list of operations, applied in order, naming source word
        numbers (they never shift): {"op":"delete_words","from_word":3,"to_word":9}, {"op":"keep_words",...},
        {"op":"move_words","from_word":10,"to_word":20,"before_word":0},
        {"op":"delete_range","start_ms":0,"end_ms":5000}, {"op":"keep_range",...},
        {"op":"remove_fillers","words":["like"]}, {"op":"remove_silences","min_silence_ms":700,"keep_ms":250},
        {"op":"reset"}. Returns what was cut, put back or moved. Nothing is rendered."""
        return api("POST", project(project_id) + "/edits", {"ops": ops, **({"label": label} if label else {})})

    @server.tool()
    def list_edits(project_id: str) -> list:
        """A project's edit history: who made each edit, what it changed, whether it was undone."""
        return api("GET", project(project_id) + "/edits")

    @server.tool()
    def undo_edit(project_id: str) -> dict:
        """Take back the latest edit still in force."""
        return api("POST", project(project_id) + "/edits/undo")

    @server.tool()
    def edit_with_instruction(project_id: str, instruction: str, render: bool = False) -> dict:
        """Say what you want in plain words ("tighten the intro", "cut the first minute"). The server's editing agent
        edits the cut and answers with the edits it made and their diff. Needs the agent switched on; it spends from
        the account's agent budget."""
        return api("POST", project(project_id) + "/instructions", {"instruction": instruction, "render": render})

    @server.tool()
    def render(
        project_id: str,
        aspect: Literal["source", "9:16"] = "source",
        caption_style: str | None = None,
        normalize: bool = True,
    ) -> dict:
        """Render the project's current cut (a job). Its files: the video or audio, captions, the edited transcript,
        and the cut as edit.otio, edit.fcpxml and edit.edl for a desktop editor."""
        body = {"aspect": aspect, "normalize": normalize, **({"caption_style": caption_style} if caption_style else {})}
        return api("POST", project(project_id) + "/render", body)

    @server.tool()
    def make_clips(
        project_id: str, count: int = 3, min_seconds: int = 20, max_seconds: int = 60, caption_style: str | None = "pop"
    ) -> dict:
        """Pick the strongest 9:16 highlights from the current cut and render each with captions (a job)."""
        body = {"count": count, "min_seconds": min_seconds, "max_seconds": max_seconds, "caption_style": caption_style}
        return api("POST", project(project_id) + "/clips", body)

    @server.tool()
    def clean_audio(project_id: str, denoise: bool = True, eq: bool = True, target_lufs: float = -16.0) -> dict:
        """Denoise, equalise and level the sound (a job). The result is a new project with the same words and cut."""
        return api("POST", project(project_id) + "/cleanup", {"denoise": denoise, "eq": eq, "target_lufs": target_lufs})

    @server.tool()
    def revoice_phrase(project_id: str, from_word: int, to_word: int, text: str, voice: str | None = None) -> dict:
        """Say a phrase again: words from_word..to_word become `text`, spoken by a text-to-speech voice (list_voices)
        and spliced in (a job). Needs `voice` unless the project was made from a generated video. New project."""
        return api(
            "POST",
            project(project_id) + "/revoice",
            {"from_word": from_word, "to_word": to_word, "text": text, **({"voice": voice} if voice else {})},
        )

    @server.tool()
    def export_timeline(
        project_id: str, format: Literal["otio", "fcpxml", "edl"] = "otio", save_to: str | None = None
    ) -> str:
        """The current cut as a timeline for a desktop editor. Returns the text, or saves it to `save_to`."""
        text = make_client().studio_text(project(project_id) + "/timeline", {"format": format})
        if save_to:
            _safe_save_path(save_to).write_text(text, encoding="utf-8")
            return f"saved {len(text)} characters to {save_to}"
        return text

    @server.tool()
    def make_animated_video(
        topic: str,
        format: Literal["short_reflection", "short_reflection_vertical", "long_listicle"] = "short_reflection",
        aspect: Literal["16:9", "9:16"] = "16:9",
        name: str | None = None,
    ) -> dict:
        """Make a whole animated video from a topic (a job, slow and paid by the server's operator). The result has a
        project_id of a new project that is already transcribed. Needs the server to have animation switched on."""
        return api(
            "POST",
            "/v1/studio/animations",
            {"topic": topic, "format": format, "aspect": aspect, **({"name": name} if name else {})},
        )

    @server.tool()
    def list_jobs(limit: int = 20) -> list:
        """Recent jobs, newest first: videos and studio jobs (see each one's kind)."""
        return make_client().jobs(limit)

    @server.tool()
    def wait_for_job(job_id: str, timeout_seconds: int = 120) -> dict:
        """Hold on a job until it succeeds, fails or is cancelled, or the time is up (then it still shows running)."""
        return make_client().wait_for_job(job_id, min(max(timeout_seconds, 1), 900))

    @server.tool()
    def cancel_job(job_id: str) -> dict:
        """Stop a queued or running job."""
        return make_client().cancel(job_id)

    @server.tool()
    def download_job_files(job_id: str, dest_dir: str, names: list[str] | None = None) -> dict:
        """Save a finished job's files (the video, transcripts, edit files, clips) into a folder on this computer."""
        client, folder = make_client(), Path(dest_dir)
        links = client.files(job_id)
        saved = {}
        for file_name, url in links.items():
            if names is None or file_name in names:
                dest = _safe_download_target(folder, file_name)
                saved[file_name] = str(client.download(url, dest))
        return {"saved": saved}

    @server.tool()
    def get_studio_usage(days: int = 30) -> dict:
        """Minutes processed, files rendered, images made and characters spoken over the last days."""
        return api("GET", "/v1/studio/usage", params={"days": days})

    @server.tool()
    def get_studio_capabilities() -> dict:
        """What this server offers: speech models, edit operations, caption styles, timeline formats, animation."""
        return api("GET", "/v1/studio/capabilities")

    return server


def main() -> None:
    try:
        server = build_server()
    except ImportError:
        sys.exit("the MCP server needs the mcp extra: pip install 'video-studio[mcp]'")
    try:
        ClientConfig.load()
    except ClientError as exc:
        sys.exit(str(exc))
    server.run("stdio")


if __name__ == "__main__":
    main()
