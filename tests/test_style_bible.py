"""Tests for per-tenant versioned style bibles backed by ChannelProfileVersion + director.models.StyleBible."""

import uuid

import video_studio.api  # noqa: F401
from video_studio.config import Settings
from video_studio.director import plan, shots
from video_studio.director.context import Ctx, DirectorDeps
from video_studio.director.llm import Director, ReplayChat
from video_studio.director.models import Brief, DirectorScript, Line, StyleBible, Verification
from video_studio.director.runner import config_from
from video_studio.style_bible import director_prompt_block
from video_studio.templates import get_template


def test_style_bible_stored_in_channel_profile_version_not_presets(client, make_tenant):
    _, h_a = make_tenant("bible-a")
    _, h_b = make_tenant("bible-b")

    # Style bibles are NOT stored in presets anymore (kind="style_bible" must be rejected on /v1/presets).
    via_presets = client.post(
        "/v1/presets",
        json={"kind": "style_bible", "name": "PresetBible", "config": {"notes": "should not be in presets"}},
        headers=h_a,
    )
    assert via_presets.status_code == 422

    # Dedicated /v1/style-bibles API stores the canonical director.models.StyleBible on ChannelProfileVersion.
    r1 = client.post(
        "/v1/style-bibles",
        json={
            "name": "ChannelMain",
            "style_id": "pixel_art",
            "activate": True,
            "config": {"narrator_max_words": 7, "notes": "first version"},
        },
        headers=h_a,
    )
    assert r1.status_code == 201, r1.text
    b1 = r1.json()
    assert b1["version"] == 1
    assert b1["active"] is True
    assert b1["style_id"] == "pixel_art"
    assert b1["channel_profile_id"] == b1["id"]
    assert b1["config"]["narrator_max_words"] == 7
    assert isinstance(StyleBible.model_validate(b1["config"]), StyleBible)

    # Confirm it lives as a real ChannelProfileVersion via /v1/channels!
    ch = client.get(f"/v1/channels/{b1['channel_profile_id']}", headers=h_a)
    assert ch.status_code == 200, ch.text
    assert ch.json()["version"] == 1
    assert ch.json()["config"]["style_bible"]["style_id"] == "pixel_art"
    assert ch.json()["config"]["style_bible"]["narrator_max_words"] == 7

    # Duplicate slug/name -> 409
    dup = client.post("/v1/style-bibles", json={"name": "ChannelMain"}, headers=h_a)
    assert dup.status_code == 409

    # Edit bumps ChannelProfileVersion and keeps version 1 immutable in channel_profile_versions.
    edited = client.patch(
        f"/v1/style-bibles/{b1['id']}",
        json={
            "config": {"text_rules": {"narrator_max_words": 5}, "notes": "tighter captions"},
            "rewrite_for_style": "ink_wash",
        },
        headers=h_a,
    )
    assert edited.status_code == 200, edited.text
    b2 = edited.json()
    assert b2["version"] == 2
    assert b2["style_id"] == "ink_wash"
    assert b2["config"]["narrator_max_words"] == 5

    # Historical version lookup via both /v1/style-bibles and /v1/channels/{id}/versions/1
    v1 = client.get(f"/v1/style-bibles/{b1['id']}", params={"version": 1}, headers=h_a)
    assert v1.status_code == 200
    assert v1.json()["version"] == 1
    assert v1.json()["style_id"] == "pixel_art"
    assert v1.json()["config"]["narrator_max_words"] == 7

    ch_v1 = client.get(f"/v1/channels/{b1['channel_profile_id']}/versions/1", headers=h_a)
    assert ch_v1.status_code == 200
    assert ch_v1.json()["config"]["style_bible"]["style_id"] == "pixel_art"

    # Second bible + switching active via /use (does not bump creative version)
    r2 = client.post("/v1/style-bibles", json={"name": "SecondShow", "style_id": "chalkboard"}, headers=h_a)
    assert r2.status_code == 201
    b_second = r2.json()
    assert b_second["active"] is False

    use = client.post(f"/v1/style-bibles/{b_second['id']}/use", headers=h_a)
    assert use.status_code == 200 and use.json()["active"] is True and use.json()["version"] == 1

    active = client.get("/v1/style-bibles/active", headers=h_a)
    assert active.status_code == 200 and active.json()["id"] == b_second["id"]

    # First bible is now inactive
    prev = client.get(f"/v1/style-bibles/{b1['id']}", headers=h_a)
    assert prev.json()["active"] is False

    # Tenant isolation: tenant B cannot see, edit, activate, or delete tenant A's bible
    assert client.get("/v1/style-bibles", headers=h_b).json() == []
    assert client.get("/v1/style-bibles/active", headers=h_b).status_code == 404
    assert client.get(f"/v1/style-bibles/{b1['id']}", headers=h_b).status_code == 404
    assert client.patch(f"/v1/style-bibles/{b1['id']}", json={"name": "Stolen"}, headers=h_b).status_code == 404
    assert client.post(f"/v1/style-bibles/{b1['id']}/use", headers=h_b).status_code == 404
    assert client.delete(f"/v1/style-bibles/{b1['id']}", headers=h_b).status_code == 404

    # Delete clears style_bible on the ChannelProfile so it disappears from /v1/style-bibles
    assert client.delete(f"/v1/style-bibles/{b_second['id']}", headers=h_a).status_code == 200
    assert client.get(f"/v1/style-bibles/{b_second['id']}", headers=h_a).status_code == 404


def test_director_loads_and_obeys_active_style_bible(tmp_path):
    """Director brief + shots stages inject the active StyleBible and override ShotList.style from it."""
    active_bible = {
        "id": str(uuid.uuid4()),
        "name": "InkNoir",
        "version": 3,
        "style_id": "ink_wash",
        "config": StyleBible(
            style_id="ink_wash",
            look="Ink wash parchment with stark midnight shadows",
            palette="#f3efe6, #e6dfd1, #1f2421, #b5382a, #141615",
            lighting="Single lantern rim highlight",
            lens="locked wide stage",
            avoid=["neon gradients", "stock photos"],
            narrator_max_words=6,
        ).model_dump(mode="json"),
    }
    block = director_prompt_block(active_bible)
    assert "InkNoir" in block and "max 6 words" in block and "Ink wash parchment" in block

    chat = ReplayChat(
        [
            {
                "step": "brief",
                "reply": {
                    "audience": "Animated short-film viewers",
                    "goal": "Feel quiet momentum",
                    "tone": "contemplative, stark",
                    "length_s": 30,
                    "key_message": "Small daily habits compound.",
                },
            },
            {
                "step": "shots",
                "reply": {
                    "style": {
                        "look": "generic look",
                        "palette": "generic palette",
                        "lighting": "flat",
                        "lens": "50mm",
                        "avoid": ["watermarks"],
                    },
                    "shots": [
                        {
                            "id": "s1",
                            "beat": "b1",
                            "line": 0,
                            "intent": "Character lights lantern",
                            "source": "stock_photo",
                            "subject": "lantern",
                            "exclude": [],
                            "query": "dark paper lantern",
                            "prompt": "",
                            "camera": "static",
                            "on_screen": "DAY 1",
                            "weight": 1.0,
                        },
                        {
                            "id": "s2",
                            "beat": "b1",
                            "line": 1,
                            "intent": "Ink brush sweeps",
                            "source": "stock_photo",
                            "subject": "brush",
                            "exclude": [],
                            "query": "calligraphy brush ink",
                            "prompt": "",
                            "camera": "push in",
                            "on_screen": "",
                            "weight": 1.0,
                        },
                        {
                            "id": "s3",
                            "beat": "b1",
                            "line": 2,
                            "intent": "Dawn breaks",
                            "source": "stock_photo",
                            "subject": "horizon",
                            "exclude": [],
                            "query": "misty mountain dawn",
                            "prompt": "",
                            "camera": "static",
                            "on_screen": "",
                            "weight": 1.0,
                        },
                    ],
                },
            },
        ]
    )
    settings = Settings()
    ctx = Ctx(
        topic="How quiet habits build momentum",
        job_dir=tmp_path,
        settings=settings,
        template=get_template("bold"),
        director=Director(chat, config_from(settings)),
        deps=DirectorDeps(chat=chat, tts=lambda _v, _s: None),  # type: ignore[arg-type]
        style_bible=active_bible,
    )

    brief = plan.run_brief(ctx, "")
    assert isinstance(brief, Brief)
    assert "ACTIVE STYLE BIBLE (InkNoir, v3, style=ink_wash)" in chat.last_user["brief"]

    ctx.artifacts["brief"] = brief
    ctx.artifacts["verify"] = Verification(
        method="skipped",
        script=DirectorScript(
            title="Momentum",
            lines=[
                Line(beat="b1", text="Day one begins quietly."),
                Line(beat="b1", text="Each stroke adds weight."),
                Line(beat="b1", text="Then the horizon clears."),
            ],
        ),
    )
    shot_list = shots.run_shots(ctx, "")
    assert "ACTIVE STYLE BIBLE (InkNoir" in chat.last_user["shots"]
    assert shot_list.style.look == "Ink wash parchment with stark midnight shadows"
    assert shot_list.style.lighting == "Single lantern rim highlight"
    assert shot_list.style.lens == "locked wide stage"
    assert "neon gradients" in shot_list.style.avoid
    assert "watermarks" in shot_list.style.avoid
