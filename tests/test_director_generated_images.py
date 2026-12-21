"""Ownership and billing on the strict OpenRouter Images Director path."""

import base64
import hashlib
import io
import json
from decimal import Decimal

import httpx
import pytest
from PIL import Image

from tests import director_fixtures as fx
from tests.test_director_gates import _script, ctx
from tests.test_openrouter_images import setup_provider
from video_studio.director import media, timing
from video_studio.director.generated_images import stage_image
from video_studio.director.llm import CapReached
from video_studio.director.models import (
    AssetSet,
    Candidate,
    CandidateScore,
    Shot,
    ShotChoice,
    ShotList,
    StyleBible,
    Verification,
    Voice,
    VoiceLine,
)
from video_studio.providers.base import ProviderError
from video_studio.providers.openrouter_images import DEFAULT_MODEL, JOURNAL, OpenRouterImageProvider


def strict_context(directory):
    shots = ShotList(
        style=StyleBible(look="dark ink", palette="indigo", lighting="soft", lens="35mm"),
        shots=[Shot(id=f"s{i + 1}", beat="b1", line=i, intent="bell in kitchen", source="ai_image") for i in range(3)],
    )
    voice = Voice(
        voice="v",
        speed=1.0,
        wpm=150,
        loudness_lufs=-17,
        file="narration.wav",
        sha256="a" * 64,
        lines=[
            VoiceLine(beat="b1", file="line.wav", start_ms=at, duration_ms=length, words=2)
            for at, length in ((0, 6300), (6300, 700), (7000, 3000))
        ],
    )
    lines = _script(
        ("b1", "First line.", "Changed spoken text."), ("b1", "Second line.", ""), ("b1", "Third line.", "")
    )
    choices = []
    for shot in shots.shots:
        ident = f"orimage-{shot.id}-p1"
        candidate = Candidate(
            id=ident,
            source="openrouter_image",
            kind="image",
            path=f"director/candidates/{ident}.png",
            thumb=f"director/candidates/thumbs/{ident}.jpg",
        )
        rating = CandidateScore(index=0, relevance=9, quality=8, style=9)
        choices.append(
            ShotChoice(
                shot=shot.id,
                attempts=1,
                candidate=candidate,
                score=rating.total,
                scores=[rating],
                file=f"media/{ident}.png",
                sha256=hashlib.sha256(ident.encode()).hexdigest(),
            )
        )
    context = ctx(
        directory,
        shots=shots,
        vision=AssetSet(choices=choices),
        voice=voice,
        verify=Verification(method="factcheck", script=lines),
    )
    context.deps.generated_images_only = True
    return context


def test_asset_gate_rejects_a_missing_image_even_with_others_in_the_same_beat(tmp_path):
    from video_studio.director.models import CandidatePool

    c = strict_context(tmp_path)
    pool = CandidatePool(shots={choice.shot: [choice.candidate] for choice in c.artifacts["vision"].choices})
    assert media.gate_assets(c, pool).passed
    pool.shots["s2"] = []
    assert not media.gate_assets(c, pool).passed


def test_normal_timing_keeps_long_hold_and_short_shot_with_their_own_lines(tmp_path):
    c = strict_context(tmp_path)
    result = timing.run_timing(c, "")
    assert [(t.shot, t.start_ms) for t in result.shots] == [("s1", 0), ("s2", 6300), ("s3", 7000)]
    assert timing.gate_timing(c, result).passed
    invalid = result.model_copy(deep=True)
    invalid.shots[0].duration_ms += 250
    invalid.shots[1].start_ms += 250
    invalid.shots[1].duration_ms -= 250
    assert not timing.gate_timing(c, invalid).passed
    invalid.shots[1].shot = "s3"
    assert not timing.gate_timing(c, invalid).passed


@pytest.mark.parametrize("defect", ["missing", "dropped", "unjudged", "other_shot", "duplicate"])
def test_vision_and_timing_reject_incomplete_or_misassigned_same_beat(tmp_path, defect):
    c = strict_context(tmp_path)
    assets = c.artifacts["vision"]
    bad = assets.choices[1]
    if defect == "missing":
        assets.choices.pop(1)
    elif defect == "dropped":
        bad.candidate, bad.dropped = None, True
    elif defect == "unjudged":
        bad.scores, bad.score = [], None
    elif defect == "other_shot":
        bad.candidate, bad.file = assets.choices[0].candidate, assets.choices[0].file
    else:
        bad.sha256 = assets.choices[0].sha256
    assert not media.gate_vision(c, assets).passed
    with pytest.raises(ProviderError, match="must cover|passing vision review"):
        timing.run_timing(c, "")


@pytest.mark.parametrize("exhausted_before_judge", [True, False])
def test_exhausted_vision_never_approves_an_unreviewed_image(tmp_path, monkeypatch, exhausted_before_judge):
    c = strict_context(tmp_path)
    shot = c.artifacts["shots"].shots[0]
    candidate = c.artifacts["vision"].choices[0].candidate

    def no_budget(*args):
        raise CapReached("concurrent cap")

    monkeypatch.setattr(c.director, "can_afford", lambda role: not exhausted_before_judge)
    monkeypatch.setattr(media, "judge_candidates", no_budget)
    with pytest.raises(CapReached):
        media._judge_shot(c, shot, "spoken words", c.artifacts["shots"].style, [candidate])


def test_staged_asset_hash_matches_dispatch_and_detects_corruption(tmp_path):
    work = tmp_path / "director/candidates"
    source, _ = setup_provider(work)
    [candidate], _ = source.generate("painted kitchen bell", 1, work, "s1-p1", canvas=(1920, 1080))
    candidate.path = str(candidate.path).removeprefix(str(tmp_path) + "/")
    path, digest = stage_image(tmp_path, "s1", candidate)
    assert path == "media/orimage-s1-p1.png"
    assert hashlib.sha256((tmp_path / path).read_bytes()).hexdigest() == digest
    assert stage_image(tmp_path, "s1", candidate) == (path, digest)
    with pytest.raises(ProviderError, match="different shot"):
        stage_image(tmp_path, "s2", candidate)
    (tmp_path / candidate.path).write_bytes(b"damaged")
    with pytest.raises(ProviderError, match="checksum"):
        stage_image(tmp_path, "s1", candidate)


def test_upstream_overcharge_on_last_shot_is_recorded_and_blocks_success_and_replay(tmp_path):
    source, seen = setup_provider(tmp_path, cap="0.009", cost=0.0091)
    for message in ("billed above", "prior overcharged"):
        with pytest.raises(ProviderError, match=message):
            source.draw("kitchen", shot_id="s1", work_dir=tmp_path)
    assert len(seen) == 1 and source.recorded_cost(tmp_path) == Decimal("0.0091")
    assert json.loads((tmp_path / JOURNAL).read_bytes())["shots"]["s1"]["status"] == "overcharged"


@pytest.mark.db
@pytest.mark.render
def test_authenticated_edit_reuses_strict_director_artwork_and_preserves_exact_parent_fees(
    client, make_tenant, data_dir, monkeypatch
):
    from video_studio import jobs
    from video_studio.pipeline import Providers
    from video_studio.providers.offline import DeterministicScriptProvider

    monkeypatch.setenv("VS_DIRECTOR_MUSIC", "off")
    monkeypatch.setenv("VS_RESEARCH", "off")
    monkeypatch.setenv("VS_RESOLVE", "false")
    monkeypatch.setattr(jobs, "_max_duration_ms", lambda tenant_id: 16000)
    replies = fx.scripted()
    for row in replies:
        if row["step"] == "shots":
            for i, shot in enumerate(row["reply"]["shots"]):
                shot["prompt"] = f"An octopus explores rocky coral from angle {i}"
        elif row["step"].startswith("vision:"):
            row["reply"]["candidates"] = row["reply"]["candidates"][:1]
        elif row["step"] == "script":
            row["reply"]["lines"][0]["say"] = "Octopus arms can also think independently."
    deps, chat = fx.deps(replies)
    calls = []

    def handle(request):
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "id": DEFAULT_MODEL,
                    "endpoints": [
                        {"pricing": [{"billable": "output_image", "unit": "image", "variant": "1k", "cost_usd": 0.009}]}
                    ],
                },
            )
        body = json.loads(request.content)
        calls.append(body["prompt"])
        # Give the final media measurement a textured, different frame for each reviewed image.
        shift = int(body["prompt"].split("angle ")[1].split(".")[0]) * 20
        img = Image.radial_gradient("L").resize((576, 1024)).point(lambda pixel: (pixel + shift) % 256).convert("RGB")
        img.paste((75 + shift, 121, 149), (80, 80, 280, 380))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return httpx.Response(
            200,
            json={
                "generation_id": "gen-" + str(shift),
                "usage": {"cost": 0.009},
                "data": [{"b64_json": base64.b64encode(buf.getvalue()).decode()}],
            },
        )

    source = OpenRouterImageProvider(
        "mock-token", max_job_usd="0.027", client=httpx.Client(transport=httpx.MockTransport(handle))
    )
    deps.generated_images_only, deps.images, deps.stock = True, source, None
    monkeypatch.setattr(
        jobs,
        "_job_providers",
        lambda *args, **kwargs: Providers(DeterministicScriptProvider(), source, fx.ToneTTS(1), director=deps),
    )
    tenant, headers = make_tenant("strict-edit-ownership")
    posted = client.post(
        "/v1/jobs", headers=headers, json={"topic": "Why octopuses are so intelligent", "template": "calm"}
    )
    assert posted.status_code == 202, posted.text
    ident = posted.json()["id"]
    parent = client.get(f"/v1/jobs/{ident}", headers=headers).json()
    assert parent["status"] == "succeeded", parent["error"]
    assert parent["result"]["media_cost_usd"] == 0.027 and len(calls) == 3
    assert "Octopus arms can also think independently." in chat.last_user["vision:s1:1"]
    assert "Octopus arms can also think independently." in chat.last_user["shots"]
    edited = client.post(
        f"/v1/jobs/{ident}/edits", headers=headers, json={"captions": [{"index": 0, "text": "Arms that think"}]}
    )
    assert edited.status_code == 202, edited.text
    child = client.get(f"/v1/jobs/{edited.json()['id']}", headers=headers).json()
    assert child["status"] == "succeeded", child["error"]
    assert child["source_job_id"] == ident and child["result"]["media_cost_usd"] == 0 and len(calls) == 3
    base = data_dir / "tenants" / tenant / "jobs"
    assert not (base / child["id"] / "director").exists()
    assert parent["result"]["sha256"] != child["result"]["sha256"]
    for asset in json.loads((base / child["id"] / "media.json").read_bytes()):
        assert asset["path"].startswith("media/orimage-")
        assert hashlib.sha256((base / child["id"] / asset["path"]).read_bytes()).hexdigest() == asset["sha256"]


def test_strict_vision_settles_image_regeneration_before_admitting_another_judge(tmp_path, monkeypatch):
    import threading

    from video_studio.director.models import CandidatePool, VisionVerdict

    c = strict_context(tmp_path)
    c.artifacts["assets"] = CandidatePool(shots={v.shot: [v.candidate] for v in c.artifacts["vision"].choices})
    entering = threading.Event()
    other_judge = threading.Event()
    calls = []

    def judge(context, shot, line, style, candidates, attempt):
        if shot.id != "s1":
            entering.wait(2)
            other_judge.set()
        context.director.charge(f"vision:{shot.id}:{attempt}", "judge", 0.01)
        calls.append(("judge", shot.id))
        return VisionVerdict(
            candidates=[
                CandidateScore(index=0, relevance=3 if shot.id == "s1" and attempt == 1 else 9, quality=8, style=8)
            ]
        )

    def regenerate(context, shot, style, query, prompt, page, exclude, notes):
        entering.set()
        # An overlapping judge would use the credit already reserved for this reply.
        other_judge.wait(0.15)
        calls.append(("image", shot.id))
        context.director.charge(f"assets:{shot.id}-p{page}", "openrouter_image", 0.009)
        return [c.artifacts["assets"].shots[shot.id][0].model_copy(update={"id": f"orimage-{shot.id}-p{page}"})]

    monkeypatch.setattr(media, "judge_candidates", judge)
    monkeypatch.setattr(media, "candidates_for", regenerate)
    c.director.charge("earlier", "writer", 0.9709)
    with pytest.raises(CapReached):
        media.run_vision(c, "")
    assert calls == [("judge", "s1"), ("image", "s1"), ("judge", "s1")]
    assert c.director.spent == 0.9999 and c.director.spent <= c.director.config.max_usd
