"""HTTP API & tenant-isolation integration tests for Channel Studio."""

from __future__ import annotations

import base64
import uuid

import pytest

from video_studio import channel_studio as cs

pytestmark = pytest.mark.db


def test_channel_studio_wizard_crud_episodes_packaging_and_tenant_isolation(client, make_tenant):
    _, auth_a = make_tenant(f"cs-api-a-{uuid.uuid4().hex[:8]}")
    _, auth_b = make_tenant(f"cs-api-b-{uuid.uuid4().hex[:8]}")

    # Step 1: Niche research
    r = client.post(
        "/v1/channel-studio/wizard/research-niches",
        json={"niches": ["animal facts", "stoic philosophy", "science what ifs"]},
        headers=auth_a,
    )
    assert r.status_code == 200, r.text
    assert len(r.json()["candidates"]) == 3

    # Step 2: Style frame
    r = client.post(
        "/v1/channel-studio/wizard/style-frame",
        json={"niche": "animal facts", "look_prompt": "stylized 3D family animated axolotl in warm underwater light"},
        headers=auth_a,
    )
    assert r.status_code == 201, r.text
    frame_id = r.json()["style_frame_id"]
    assert client.get(f"/v1/channel-studio/wizard/style-frames/{frame_id}", headers=auth_a).status_code == 200
    assert client.get(f"/v1/channel-studio/wizard/style-frames/{frame_id}", headers=auth_b).status_code == 404

    # Step 3: 2 narrator voice samples
    r = client.post(
        "/v1/channel-studio/wizard/voice-samples",
        json={"niche": "animal facts", "styles": ["calm", "playful"]},
        headers=auth_a,
    )
    assert r.status_code == 201, r.text
    samples = r.json()["samples"]
    assert len(samples) == 2
    sid = samples[1]["sample_id"]
    assert client.get(f"/v1/channel-studio/wizard/voice-samples/{sid}", headers=auth_a).status_code == 200
    assert client.get(f"/v1/channel-studio/wizard/voice-samples/{sid}", headers=auth_b).status_code == 404

    # Step 4: Save Channel Brain
    slug = f"animal-facts-{uuid.uuid4().hex[:6]}"
    r = client.post(
        "/v1/channel-studio/channels",
        json={
            "slug": slug,
            "name": "Animal Facts",
            "niche": "animal facts",
            "style_frame_id": frame_id,
            "narrator_voice": samples[1]["voice_id"],
            "narrator_voice_style": "playful",
        },
        headers=auth_a,
    )
    assert r.status_code == 201, r.text
    ch = r.json()
    cid = ch["id"]
    assert ch["channel_profile_id"] is not None
    assert len(ch["script_template"]) == 5

    # Duplicate slug rejected 409
    dup = client.post(
        "/v1/channel-studio/channels",
        json={"slug": slug, "name": "Dup", "niche": "animal facts"},
        headers=auth_a,
    )
    assert dup.status_code == 409

    # Tenant isolation on channels (404, never 403)
    assert client.get(f"/v1/channel-studio/channels/{cid}", headers=auth_b).status_code == 404
    assert client.patch(f"/v1/channel-studio/channels/{cid}", json={"name": "Hack"}, headers=auth_b).status_code == 404
    assert client.delete(f"/v1/channel-studio/channels/{cid}", headers=auth_b).status_code == 404

    # Channel art (pfp + banner)
    art_r = client.post(f"/v1/channel-studio/channels/{cid}/art", json={"cast_labels": ["Axolotl"]}, headers=auth_a)
    assert art_r.status_code == 201, art_r.text
    assert client.get(f"/v1/channel-studio/channels/{cid}/art/profile", headers=auth_a).status_code == 200
    assert client.get(f"/v1/channel-studio/channels/{cid}/art/banner", headers=auth_a).status_code == 200
    assert client.get(f"/v1/channel-studio/channels/{cid}/art/profile", headers=auth_b).status_code == 404

    # Episode pipeline + packaging + region edit + human approval gate
    ep_r = client.post(
        f"/v1/channel-studio/channels/{cid}/episodes",
        json={"topic": "The axolotl can regrow its own legs", "render_mp4": False},
        headers=auth_a,
    )
    assert ep_r.status_code == 201, ep_r.text
    ep = ep_r.json()
    eid = ep["id"]
    assert ep["publish_authorized"] is False
    assert ep["qa_report"]["all_scenes_passed"] is True

    # Packaging: 3 thumbnails + titles + phone legibility
    pk_r = client.post(f"/v1/channel-studio/episodes/{eid}/packaging", json={}, headers=auth_a)
    assert pk_r.status_code == 201, pk_r.text
    pkg = pk_r.json()
    assert len(pkg["thumbnails"]) == 3
    assert len(pkg["title_ideas"]) >= 3
    assert pkg["recommended_thumbnail_index"] in (0, 1, 2)

    # Region-targeted edit ("brighten only the leg")
    ed_r = client.post(
        f"/v1/channel-studio/episodes/{eid}/packaging/edit-region",
        json={
            "thumbnail_index": 1,
            "instruction": "brighten only the glowing leg",
            "region": "bottom_right",
            "operation": "brighten",
            "strength": 1.5,
        },
        headers=auth_a,
    )
    assert ed_r.status_code == 200, ed_r.text
    assert ed_r.json()["edit"]["outside_untouched"] is True
    assert ed_r.json()["edit"]["outside_mask_max_diff"] == 0

    # Standalone thumbnail legibility endpoint
    sample_png = cs.render_stylized_frame(
        width=640, height=360, palette=["#0b253a", "#144966", "#ff8fab", "#ffd166", "#ffffff"], badge_text="BOOM!"
    )
    leg_r = client.post(
        "/v1/channel-studio/thumbnails/legibility",
        json={"image_b64": base64.b64encode(sample_png).decode("ascii"), "text_overlay": "BOOM!"},
        headers=auth_a,
    )
    assert leg_r.status_code == 200, leg_r.text
    assert leg_r.json()["passed"] is True

    # Human approval & rejection
    app_r = client.post(f"/v1/channel-studio/episodes/{eid}/approve", json={"notes": "Ship it"}, headers=auth_a)
    assert app_r.status_code == 200
    assert app_r.json()["publish_authorized"] is True
    assert client.post(f"/v1/channel-studio/episodes/{eid}/approve", json={}, headers=auth_b).status_code == 404

    # Batch creation
    bat_r = client.post(
        f"/v1/channel-studio/channels/{cid}/batches",
        json={"topics": ["Tardigrade", "Mantis shrimp"], "render_mp4": False},
        headers=auth_a,
    )
    assert bat_r.status_code == 201, bat_r.text
    bid = bat_r.json()["id"]
    assert len(bat_r.json()["episodes"]) == 2
    assert client.get(f"/v1/channel-studio/batches/{bid}", headers=auth_a).status_code == 200
    assert client.get(f"/v1/channel-studio/batches/{bid}", headers=auth_b).status_code == 404

    # Cleanup
    assert client.delete(f"/v1/channel-studio/channels/{cid}", headers=auth_a).status_code == 200
