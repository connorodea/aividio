"""Unit + integration tests for VS-10-011: multi-speaker podcast/dialogue videos and AI news scripts.

Covers:
- Dialogue markup parsing, validation, per-speaker distinct voice enforcement, and Voicebox consent attestation
- SSRF-guarded RSS 2.0 / Atom news feed fetching (mocked HTTP, redirect checks, XXE/size caps, private IP refusal)
- Source-citing news description builder and closing Sources card
- Full REST API CRUD + render + 409 conflict + strict cross-tenant 404 isolation
- GraphQL parity (`dialogue`, `dialogues`, `deleteDialogue`) including tenant isolation
- Real playable MP4 end-to-end render through the pipeline & job runner with real eSpeak NG per-speaker voices
  and ffprobe verification (1080x1920 H.264 + AAC audible audio, duration within 150ms of timeline,
  speaker labels in captions.srt, description.txt + metadata.json citing all news sources, closing Sources card)
"""

from __future__ import annotations

import shutil
import subprocess
import uuid
import zipfile
from pathlib import Path

import httpx
import pytest

from video_studio import dialogue as dlg
from video_studio.config import Settings, get_settings
from video_studio.db import JobStatus
from video_studio.jobs import execute
from video_studio.providers.base import ProviderError
from video_studio.render import probe

RSS_FIXTURE = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Global Science Wire</title>
    <link>https://news.example.com</link>
    <item>
      <title>New Solid-State Battery Reaches 500 Wh/kg Milestone</title>
      <link>https://news.example.com/articles/solid-state-500</link>
      <description><![CDATA[<p>Engineers demonstrated a solid-state battery cell
        exceeding 500 Wh/kg in independent tests.</p>]]></description>
      <pubDate>Tue, 10 Nov 2026 14:30:00 GMT</pubDate>
    </item>
    <item>
      <title>Grid-Scale Storage Costs Drop 28 Percent Year Over Year</title>
      <link>https://news.example.com/articles/grid-storage-28</link>
      <description>Utility-scale battery installations accelerated as manufacturing capacity doubled.</description>
      <pubDate>Mon, 09 Nov 2026 09:00:00 GMT</pubDate>
    </item>
    <item>
      <title>Insecure Non-HTTPS Item Should Be Dropped</title>
      <link>http://insecure.example.com/dropped</link>
      <description>Plain HTTP links are never cited.</description>
    </item>
  </channel>
</rss>
"""

ATOM_FIXTURE = b"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Clean Energy Daily</title>
  <entry>
    <title>European Factories Expand Sodium-Ion Battery Lines</title>
    <link rel="alternate" href="https://energy.example.org/sodium-ion-2026"/>
    <updated>2026-11-11T10:00:00Z</updated>
    <summary>Three plants announced sodium-ion battery production lines targeting cold-weather EVs.</summary>
  </entry>
</feed>
"""


def _kokoro_voices_file(path: Path, names: list[str]) -> Path:
    with zipfile.ZipFile(path, "w") as z:
        for name in names:
            z.writestr(f"{name}.npy", b"0" * 16)
    return path


def _tenant(make_tenant, label: str):
    return make_tenant(f"dlg-{label}-{uuid.uuid4().hex[:8]}")


# ------------------------------------------------------------------ 1. Unit tests (no DB)


def test_speaker_spec_requires_consent_for_voicebox_and_rejects_bad_ids():
    # Built-in commercial synthetic voices need no consent_attestation.
    s = dlg.SpeakerSpec(id="Host", name="Maya", voice="en-us+f3", speed=1.05, accent_color="#38bdf8")
    assert s.id == "host"
    assert s.accent_color == "#38BDF8"

    # Custom/cloned Voicebox voice without consent -> rejected.
    with pytest.raises(ValueError, match="consent_attestation"):
        dlg.SpeakerSpec(id="guest", name="Alex", voice="voicebox:alex-clone")

    # Too-short consent -> rejected.
    with pytest.raises(ValueError, match="consent_attestation"):
        dlg.SpeakerSpec(id="guest", name="Alex", voice="voicebox:alex-clone", consent_attestation="ok")

    # Explicit consent -> accepted.
    ok = dlg.SpeakerSpec(
        id="guest",
        name="Alex",
        voice="voicebox:alex-clone",
        consent_attestation="Written consent from Alex on file (2026-11-10).",
    )
    assert ok.voice == "voicebox:alex-clone"

    # Bad hex color or control chars -> rejected.
    with pytest.raises(ValueError, match="hex"):
        dlg.SpeakerSpec(id="host", name="Maya", voice="en-us+f3", accent_color="blue")
    with pytest.raises(ValueError, match="speaker id"):
        dlg.SpeakerSpec(id="1bad", name="Maya", voice="en-us+f3")


def test_dialogue_validation_enforces_distinct_voices_and_kokoro_catalog(tmp_path):
    vfile = _kokoro_voices_file(tmp_path / "voices.bin", ["af_heart", "bm_george", "bf_emma"])
    ksettings = Settings(tts_provider="kokoro", kokoro_voices=vfile, data_dir=tmp_path)

    s1 = dlg.SpeakerSpec(id="host", name="Host", voice="af_heart")
    s2 = dlg.SpeakerSpec(id="guest", name="Guest", voice="bm_george")
    turns = [
        dlg.DialogueTurn(speaker="host", text="Welcome to our show about battery chemistry."),
        dlg.DialogueTurn(speaker="guest", text="Great to be here to break down the latest cells."),
    ]
    dlg.validate_dialogue_bundle(ksettings, mode="dialogue", speakers=[s1, s2], turns=turns, sources=[])

    # Duplicate voice across dialogue speakers -> rejected.
    same_voice = dlg.SpeakerSpec(id="guest", name="Guest", voice="af_heart")
    with pytest.raises(ValueError, match="distinct voices"):
        dlg.validate_dialogue_bundle(ksettings, mode="dialogue", speakers=[s1, same_voice], turns=turns, sources=[])

    # Unknown Kokoro voice -> rejected.
    unknown_voice = dlg.SpeakerSpec(id="guest", name="Guest", voice="zm_nobody")
    with pytest.raises(ValueError, match="unknown voice"):
        dlg.validate_dialogue_bundle(ksettings, mode="dialogue", speakers=[s1, unknown_voice], turns=turns, sources=[])

    # Single speaker talking in dialogue mode -> rejected.
    monologue = [
        dlg.DialogueTurn(speaker="host", text="I am talking by myself on line one today."),
        dlg.DialogueTurn(speaker="host", text="And still talking by myself on line two today."),
    ]
    with pytest.raises(ValueError, match="at least 2 distinct speakers"):
        dlg.validate_dialogue_bundle(ksettings, mode="dialogue", speakers=[s1, s2], turns=monologue, sources=[])

    # Kokoro voice on espeak server -> rejected (no silent substitution).
    esettings = Settings(tts_provider="espeak", data_dir=tmp_path)
    with pytest.raises(ValueError, match="unknown voice for espeak"):
        dlg.validate_dialogue_bundle(esettings, mode="dialogue", speakers=[s1, s2], turns=turns, sources=[])


def test_parse_dialogue_markup_and_roundtrip():
    speakers = [
        dlg.SpeakerSpec(id="host", name="Maya", voice="en-us+f3"),
        dlg.SpeakerSpec(id="guest", name="Liam", voice="en-gb+m3"),
    ]
    markup = (
        "Maya: Welcome to the studio! [podcast microphones] <break 500ms>\n\n"
        "guest: Thanks for having me on today. [close up host]\n"
    )
    turns = dlg.parse_dialogue_markup(markup, speakers)
    assert len(turns) == 2
    assert turns[0].speaker == "host"
    assert turns[0].visual_note == "podcast microphones"
    assert turns[0].pause_ms == 500
    assert turns[1].speaker == "guest"
    assert turns[1].visual_note == "close up host"

    formatted = dlg.format_dialogue_markup(turns, speakers)
    assert "Maya: Welcome to the studio! [podcast microphones] <break 500ms>" in formatted
    assert "Liam: Thanks for having me on today. [close up host]" in formatted

    # Unknown speaker in markup -> rejected.
    with pytest.raises(ValueError, match="unknown speaker"):
        dlg.parse_dialogue_markup("Stranger: Hello world today.", speakers)


def test_news_source_url_ssrf_and_feed_parsing():
    # Reject non-https, javascript, localhost, private IP, and embedded credentials.
    for bad in (
        "http://example.com/news",
        "javascript:alert(1)",
        "https://localhost/rss",
        "https://127.0.0.1/rss",
        "https://169.254.169.254/latest/meta-data/",
        "https://10.0.0.5/internal",
        "https://user:pass@news.example.com/feed",
    ):
        with pytest.raises(ValueError):
            dlg.NewsSource(title="Bad Source", url=bad, publisher="Bad")

    # Parse RSS 2.0 (drops http:// item, keeps https:// items).
    rss_items = dlg.parse_feed_xml(RSS_FIXTURE, "https://news.example.com/rss.xml")
    assert len(rss_items) == 2
    assert rss_items[0].id == "S1"
    assert rss_items[0].publisher == "Global Science Wire"
    assert rss_items[0].url == "https://news.example.com/articles/solid-state-500"
    assert rss_items[0].published_at == "2026-11-10"
    assert rss_items[0].sha256 and len(rss_items[0].sha256) == 64

    # Parse Atom.
    atom_items = dlg.parse_feed_xml(ATOM_FIXTURE, "https://energy.example.org/atom.xml")
    assert len(atom_items) == 1
    assert atom_items[0].publisher == "Clean Energy Daily"
    assert atom_items[0].url == "https://energy.example.org/sodium-ion-2026"

    # Reject XXE / DOCTYPE XML.
    with pytest.raises(ProviderError, match="DOCTYPE"):
        dlg.parse_feed_xml(b"<!DOCTYPE foo><rss></rss>", "https://news.example.com/rss.xml")


def test_fetch_news_feed_mocked_http_redirect_and_size_cap():
    def handler(req: httpx.Request) -> httpx.Response:
        if str(req.url) == "https://news.example.com/redirect":
            return httpx.Response(302, headers={"Location": "https://news.example.com/rss.xml"})
        if str(req.url) == "https://news.example.com/evil-redirect":
            return httpx.Response(302, headers={"Location": "https://127.0.0.1/secret"})
        if str(req.url) == "https://news.example.com/huge":
            return httpx.Response(200, content=b"x" * 2048)
        if str(req.url) == "https://news.example.com/rss.xml":
            return httpx.Response(200, content=RSS_FIXTURE)
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        items = dlg.fetch_news_feed("https://news.example.com/redirect", http=http, check_dns=False)
        assert len(items) == 2
        assert items[0].url == "https://news.example.com/articles/solid-state-500"

        # Redirect to loopback is blocked.
        with pytest.raises(ValueError, match="public https"):
            dlg.fetch_news_feed("https://news.example.com/evil-redirect", http=http, check_dns=False)

        # Oversized feed body is blocked.
        with pytest.raises(ProviderError, match="byte limit"):
            dlg.fetch_news_feed("https://news.example.com/huge", http=http, max_bytes=512, check_dns=False)


def test_news_script_generation_cites_all_sources_in_description():
    settings = Settings(tts_provider="espeak")
    speakers = dlg.default_speakers(settings, "news")
    sources = dlg.parse_feed_xml(RSS_FIXTURE, "https://news.example.com/rss.xml")
    title, turns = dlg.generate_news_turns("Solid-state batteries", speakers, sources)
    desc = dlg.build_news_description(title, speakers, turns, sources)

    assert "Sources:" in desc
    for src in sources:
        assert src.url in desc
        assert src.publisher in desc
        assert src.title in desc
    assert any(t.source_ids for t in turns)


# ------------------------------------------------------------------ 2. API + DB + Tenant Isolation + GraphQL


@pytest.mark.db
def test_dialogue_and_news_api_lifecycle_and_tenant_isolation(client, make_tenant, monkeypatch):
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: None)
    _, auth_a = _tenant(make_tenant, "a")
    _, auth_b = _tenant(make_tenant, "b")

    # 1. GET /v1/dialogues/voices returns valid voices for current server TTS provider.
    vr = client.get("/v1/dialogues/voices", headers=auth_a)
    assert vr.status_code == 200, vr.text
    vdata = vr.json()
    assert vdata["tts_provider"]
    assert len(vdata["voices"]) >= 2
    assert len(vdata["default_dialogue_speakers"]) >= 2
    assert "voicebox:" in vdata["consent_required_prefixes"]

    # 2. Create multi-speaker podcast dialogue script (no quota charged).
    r = client.post(
        "/v1/dialogues",
        headers=auth_a,
        json={
            "topic": "Why solar microgrids scale faster",
            "mode": "dialogue",
            "speakers": vdata["default_dialogue_speakers"],
            "markup": (
                "Host: Welcome back! Today we explore why solar microgrids scale so fast. [solar panels]\n"
                "Guest: Modular inverters let small communities add storage in weeks, not years. [battery storage]"
            ),
        },
    )
    assert r.status_code == 201, r.text
    created = r.json()
    did = created["id"]
    assert created["mode"] == "dialogue"
    assert len(created["speakers"]) == 2
    assert len(created["turns"]) == 2
    assert created["job_id"] is None

    # 3. Tenant isolation: tenant B gets 404 on every resource endpoint and empty list.
    for resp in (
        client.get(f"/v1/dialogues/{did}", headers=auth_b),
        client.patch(f"/v1/dialogues/{did}", headers=auth_b, json={"title": "Hijacked title"}),
        client.post(f"/v1/dialogues/{did}/render", headers=auth_b, json={}),
        client.delete(f"/v1/dialogues/{did}", headers=auth_b),
    ):
        assert resp.status_code == 404, resp.text
        assert resp.json()["detail"] == "dialogue script not found"
        assert resp.json()["error"]["code"] == "not_found"

    listed_b = client.get("/v1/dialogues", headers=auth_b)
    assert listed_b.status_code == 200
    assert listed_b.json() == []

    # 4. Edit dialogue before rendering.
    upd = client.patch(f"/v1/dialogues/{did}", headers=auth_a, json={"title": "Solar Microgrids Explained"})
    assert upd.status_code == 200, upd.text
    assert upd.json()["title"] == "Solar Microgrids Explained"

    # 5. Render dialogue -> queues job with structured dialogue options; second render -> 409.
    rend = client.post(f"/v1/dialogues/{did}/render", headers=auth_a, json={"template": "bold", "effects": False})
    assert rend.status_code == 202, rend.text
    job = rend.json()
    assert job["options"]["dialogue"]["dialogue_id"] == did
    assert len(job["options"]["dialogue"]["speakers"]) == 2

    conflict = client.post(f"/v1/dialogues/{did}/render", headers=auth_a, json={})
    assert conflict.status_code == 409

    # Editing after render -> 409.
    assert client.patch(f"/v1/dialogues/{did}", headers=auth_a, json={"title": "Too late"}).status_code == 409

    # 6. Create AI news script with mocked RSS feed_urls -> cites sources in description.
    monkeypatch.setattr(
        "video_studio.dialogue_api.fetch_news_feeds",
        lambda urls, topic: dlg.parse_feed_xml(RSS_FIXTURE, urls[0]),
    )
    nr = client.post(
        "/v1/dialogues",
        headers=auth_a,
        json={
            "topic": "Solid-state battery breakthroughs",
            "mode": "news",
            "feed_urls": ["https://news.example.com/rss.xml"],
        },
    )
    assert nr.status_code == 201, nr.text
    news = nr.json()
    assert news["mode"] == "news"
    assert len(news["sources"]) == 2
    assert "Sources:" in news["description"]
    assert "https://news.example.com/articles/solid-state-500" in news["description"]
    assert "https://news.example.com/articles/grid-storage-28" in news["description"]

    # Filter list by mode.
    only_news = client.get("/v1/dialogues", params={"mode": "news"}, headers=auth_a)
    assert only_news.status_code == 200
    assert [item["id"] for item in only_news.json()] == [news["id"]]

    # 7. GraphQL parity + tenant isolation.
    gql_q = """
    query($id: UUID!) {
      dialogue(id: $id) {
        id mode title description
        speakers { id name voice }
        sources { id publisher url }
      }
      dialogues(mode: "news") { id mode }
    }
    """
    gql_ok = client.post("/v1/graphql", headers=auth_a, json={"query": gql_q, "variables": {"id": news["id"]}})
    assert gql_ok.status_code == 200, gql_ok.text
    gdata = gql_ok.json()["data"]
    assert gdata["dialogue"]["mode"] == "news"
    assert len(gdata["dialogue"]["sources"]) == 2
    assert "Sources:" in gdata["dialogue"]["description"]
    assert [d["id"] for d in gdata["dialogues"]] == [news["id"]]

    gql_iso = client.post("/v1/graphql", headers=auth_b, json={"query": gql_q, "variables": {"id": news["id"]}})
    assert gql_iso.status_code == 200
    assert gql_iso.json()["errors"][0]["extensions"]["code"] == "NOT_FOUND"

    # 8. Delete dialogue via GraphQL mutation.
    del_q = "mutation($id: UUID!) { deleteDialogue(id: $id) }"
    gql_del = client.post("/v1/graphql", headers=auth_a, json={"query": del_q, "variables": {"id": news["id"]}})
    assert gql_del.status_code == 200
    assert gql_del.json()["data"]["deleteDialogue"] is True
    assert client.get(f"/v1/dialogues/{news['id']}", headers=auth_a).status_code == 404


@pytest.mark.db
def test_dialogue_api_negative_validations(client, make_tenant):
    _, auth = _tenant(make_tenant, "neg")

    # News mode without sources or feed_urls -> 422.
    r = client.post("/v1/dialogues", headers=auth, json={"topic": "Daily tech news", "mode": "news"})
    assert r.status_code == 422

    # News mode with non-HTTPS source URL -> 422.
    r = client.post(
        "/v1/dialogues",
        headers=auth,
        json={
            "topic": "Daily tech news",
            "mode": "news",
            "sources": [{"title": "Local leak", "url": "http://127.0.0.1/secret", "publisher": "Bad"}],
        },
    )
    assert r.status_code == 422

    # Dialogue mode with duplicate voices across speakers -> 422.
    voices_resp = client.get("/v1/dialogues/voices", headers=auth).json()
    first_voice = voices_resp["voices"][0]["id"]
    r = client.post(
        "/v1/dialogues",
        headers=auth,
        json={
            "topic": "Two hosts same voice",
            "mode": "dialogue",
            "speakers": [
                {"id": "a", "name": "Host A", "voice": first_voice},
                {"id": "b", "name": "Host B", "voice": first_voice},
            ],
        },
    )
    assert r.status_code == 422

    # Voicebox speaker without consent_attestation -> 422.
    r = client.post(
        "/v1/dialogues",
        headers=auth,
        json={
            "topic": "Cloned podcast guest",
            "mode": "dialogue",
            "speakers": [
                {"id": "host", "name": "Host", "voice": first_voice},
                {"id": "guest", "name": "Guest", "voice": "voicebox:guest-clone"},
            ],
        },
    )
    assert r.status_code == 422

    # Voicebox speaker WITH consent but unconfigured tenant Voicebox -> 422.
    r = client.post(
        "/v1/dialogues",
        headers=auth,
        json={
            "topic": "Cloned podcast guest",
            "mode": "dialogue",
            "speakers": [
                {"id": "host", "name": "Host", "voice": first_voice},
                {
                    "id": "guest",
                    "name": "Guest",
                    "voice": "voicebox:guest-clone",
                    "consent_attestation": "Signed speaker voice consent on file 2026-11-10.",
                },
            ],
        },
    )
    assert r.status_code == 422

    # Medical topic refused when research != off.
    r = client.post(
        "/v1/dialogues",
        headers=auth,
        json={"topic": "BPC-157 peptide dosage guide for tendon healing", "mode": "dialogue"},
    )
    assert r.status_code == 422


# ------------------------------------------------------------------ 3. Real MP4 end-to-end render + ffprobe


@pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe") and shutil.which("espeak-ng")),
    reason="ffmpeg, ffprobe, and espeak-ng are required for real MP4 verification",
)
@pytest.mark.db
def test_real_mp4_multi_speaker_news_dialogue_end_to_end(client, make_tenant, monkeypatch, tmp_path):
    """End-to-end API -> DB -> worker execute() -> real 1080x1920 H.264+AAC MP4 with two distinct eSpeak voices
    and cited news sources in description.txt, metadata.json, and closing Sources card."""
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: None)
    _, auth_a = _tenant(make_tenant, "mp4-a")
    _, auth_b = _tenant(make_tenant, "mp4-b")

    # Create a 2-speaker AI news dialogue through the real HTTP API.
    create_resp = client.post(
        "/v1/dialogues",
        headers=auth_a,
        json={
            "topic": "Solid-state battery progress",
            "mode": "news",
            "speakers": [
                {"id": "anchor", "name": "Maya", "voice": "en-us+f3", "speed": 1.0, "role": "anchor"},
                {"id": "analyst", "name": "Liam", "voice": "en-gb+m3", "speed": 1.05, "role": "analyst"},
            ],
            "sources": [
                {
                    "id": "S1",
                    "title": "Solid-State Cell Reaches 500 Wh/kg",
                    "url": "https://news.example.com/articles/solid-state-500",
                    "publisher": "Global Science Wire",
                    "published_at": "2026-11-10",
                    "summary": "Independent labs confirmed 500 Wh/kg energy density.",
                },
                {
                    "id": "S2",
                    "title": "Grid Storage Costs Drop 28 Percent",
                    "url": "https://energy.example.org/grid-storage-28",
                    "publisher": "Clean Energy Daily",
                    "published_at": "2026-11-11",
                    "summary": "Utility battery installations doubled across two continents.",
                },
            ],
            "turns": [
                {
                    "speaker": "anchor",
                    "text": (
                        "Global Science Wire reports a new solid-state cell hit five hundred watt-hours per kilogram."
                    ),
                    "visual_note": "battery lab",
                    "source_ids": ["S1"],
                },
                {
                    "speaker": "analyst",
                    "text": "Clean Energy Daily adds that grid storage costs dropped twenty eight percent this year.",
                    "visual_note": "solar grid",
                    "source_ids": ["S2"],
                },
            ],
        },
    )
    assert create_resp.status_code == 201, create_resp.text
    dialogue_id = create_resp.json()["id"]

    render_resp = client.post(
        f"/v1/dialogues/{dialogue_id}/render",
        headers=auth_a,
        json={"template": "bold", "effects": False, "visuals": "stock", "show_speaker_labels": True},
    )
    assert render_resp.status_code == 202, render_resp.text
    job_id = uuid.UUID(render_resp.json()["id"])

    # Execute the queued job locally with real procedural visuals + real espeak-ng distinct per-speaker voices.
    settings = get_settings().model_copy(
        update={
            "tts_provider": "espeak",
            "media_provider": "procedural",
            "script_provider": "deterministic",
            "pipeline": "oneshot",
            "caption_timing": "estimated",
            "metadata_llm": "off",
        }
    )
    final = execute(job_id, settings, providers=None, final_attempt=True)
    assert final == JobStatus.SUCCEEDED

    # Check tenant isolation on rendered job + files.
    assert client.get(f"/v1/jobs/{job_id}", headers=auth_b).status_code == 404
    assert client.get(f"/v1/jobs/{job_id}/files", headers=auth_b).status_code == 404

    files_resp = client.get(f"/v1/jobs/{job_id}/files", headers=auth_a)
    assert files_resp.status_code == 200, files_resp.text
    files_map = files_resp.json()["files"]
    assert "output.mp4" in files_map
    assert "description.txt" in files_map
    assert "metadata.json" in files_map
    assert "captions.srt" in files_map

    # Download description.txt and metadata.json via signed URLs and assert source citations.
    desc_text = client.get(files_map["description.txt"]).text
    assert "Sources:" in desc_text
    assert "https://news.example.com/articles/solid-state-500" in desc_text
    assert "https://energy.example.org/grid-storage-28" in desc_text

    meta_json = client.get(files_map["metadata.json"]).json()
    assert "Sources:" in meta_json["description"]
    assert "https://news.example.com/articles/solid-state-500" in meta_json["description"]

    srt_text = client.get(files_map["captions.srt"]).text
    assert "Maya:" in srt_text
    assert "Liam:" in srt_text
    assert "Sources" in srt_text

    # Download real output.mp4 and verify with ffprobe + volumedetect.
    mp4_path = tmp_path / "dialogue_news.mp4"
    mp4_path.write_bytes(client.get(files_map["output.mp4"]).content)
    info = probe(mp4_path)
    video = next(s for s in info["streams"] if s["codec_type"] == "video")
    audio = next(s for s in info["streams"] if s["codec_type"] == "audio")
    assert (video["width"], video["height"]) == (1080, 1920)
    assert video["codec_name"] == "h264"
    assert audio["codec_name"] == "aac"

    tl_json = client.get(files_map["timeline.json"]).json()
    duration_ms = round(float(info["format"]["duration"]) * 1000)
    assert abs(duration_ms - tl_json["duration_ms"]) <= 150

    # Verify audible audio (not silence) via ffmpeg volumedetect.
    vol = subprocess.run(
        ["ffmpeg", "-hide_banner", "-i", str(mp4_path), "-af", "volumedetect", "-f", "null", "-"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "max_volume:" in vol.stderr
    assert "max_volume: -91.0 dB" not in vol.stderr

    # Verify per-speaker voices were recorded distinctly in verify.json / job result.
    job_detail = client.get(f"/v1/jobs/{job_id}", headers=auth_a).json()
    dlg_summary = job_detail["result"]["dialogue"]
    assert dlg_summary["mode"] == "news"
    assert dlg_summary["voices"] == {"anchor": "en-us+f3", "analyst": "en-gb+m3"}
    assert dlg_summary["sources"] == 2
    assert dlg_summary["description_file"] == "description.txt"
