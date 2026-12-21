from __future__ import annotations

import textwrap
from datetime import datetime, timezone
from typing import Iterable, List, Optional
from uuid import uuid4

from .generation.media import ImageStoryGenerator
from .generation.script import OpenAIScriptGenerator, ScriptGenerator
from .models import AssetBundle, ContentJob, JobStatus, PageConfig
from .settings import Settings, load_settings
from .storage.s3 import presign_media, upload_media


def _select_hashtags(page_config: PageConfig, candidate: Iterable[str], count: int = 10) -> List[str]:
    tags = [tag for tag in candidate if tag]
    if len(tags) >= count:
        return tags[:count]
    fallback_source = page_config.hashtag_library or [
        "#faceless",
        "#instagramautomation",
        "#digitalincome",
        "#sidehustle",
        "#reels",
        "#contentmarketing",
        "#aiautomation",
    ]
    combined = list(dict.fromkeys(tags + fallback_source))
    return combined[:count]


class ContentComposer:
    """Coordinates AI scripting, media rendering, and storage upload."""

    def __init__(
        self,
        settings: Optional[Settings] = None,
        script_generator: Optional[ScriptGenerator] = None,
        media_generator: Optional[ImageStoryGenerator] = None,
    ) -> None:
        self.settings = settings or load_settings()
        self.script_generator = script_generator or OpenAIScriptGenerator(model=self.settings.openai_model)
        self.media_generator = media_generator or ImageStoryGenerator(self.settings.media_output_dir)

    def create_job(self, page_config: PageConfig) -> ContentJob:
        job_id = str(uuid4())
        script = self.script_generator.generate(
            niche=page_config.niche,
            handle=page_config.handle,
            style=page_config.prompt_style,
        )

        caption_template = page_config.caption_template or "{caption}\n\nFollow @{handle} for more automation drops."
        caption = caption_template.format(
            caption=script.caption,
            script=script.script,
            hook=script.hook,
            handle=page_config.handle,
        )
        caption = textwrap.shorten(caption, width=2200, placeholder="…")

        local_media_path = self.media_generator.render(script, job_id, theme_hint=page_config.image_theme)
        remote_url = None
        s3_key = None
        if page_config.asset_bucket:
            key_prefix = page_config.asset_prefix or f"{page_config.id}"
            s3_key = f"{key_prefix}/{job_id}.jpg"
            remote_url = upload_media(
                local_media_path,
                page_config.asset_bucket,
                s3_key,
                content_type="image/jpeg",
                make_public=not self.settings.use_presigned_urls,
            )
            if self.settings.use_presigned_urls:
                remote_url = presign_media(page_config.asset_bucket, s3_key, expires=1800)
        else:
            remote_url = local_media_path.as_uri()

        asset_bundle = AssetBundle(
            media_type="image",
            remote_url=remote_url,
            local_path=local_media_path,
            extra={
                "hook": script.hook,
                "s3_key": s3_key,
            },
        )

        job = ContentJob(
            id=job_id,
            page_id=page_config.id,
            niche=page_config.niche,
            scheduled_at=datetime.now(timezone.utc),
            script=script.script,
            caption=caption,
            hashtags=_select_hashtags(page_config, script.hashtags),
            assets=asset_bundle,
            status=JobStatus.GENERATING,
        )
        job.metadata.update(
            {
                "hook": script.hook,
                "caption_original": script.caption,
                "image_theme": page_config.image_theme,
            }
        )
        return job
